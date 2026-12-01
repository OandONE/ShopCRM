"""HTTP routes for the sales domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    Customer,
    DeletedSale,
    Depends,
    HTMLResponse,
    HTTPException,
    InventoryMovement,
    Product,
    RedirectResponse,
    Request,
    Sale,
    SaleItem,
    SaleItemValue,
    SaleReturn,
    SaleReturnItem,
    SaleValue,
    Session,
    StoreSettings,
    User,
    WalletTransaction,
    _enrich_sale,
    _get_columns,
    _query_sale_ids,
    _sales_export_dataset,
    _wallet_balance,
    datetime,
    desc,
    engine,
    export_response,
    format_jalali_tehran,
    func,
    json,
    number_to_persian,
    render,
    require_any_permission,
    require_permission,
    require_user,
    sa_update,
    select,
    timezone,
    utcnow,
    verify_csrf,
    verify_csrf_header,
    write_audit,
)

router = APIRouter()

@router.get("/sales", response_class=HTMLResponse)
def sales_page(request: Request, user: User = Depends(require_permission("view_sales"))):
    with Session(engine) as s:
        sale_columns = _get_columns(s, scope="sale")
        sales = s.exec(select(Sale).order_by(desc(Sale.id)).limit(100)).all()
        enriched = [_enrich_sale(s, sale) for sale in sales]
    return render(request, "sales.html", sales=enriched, sale_columns=sale_columns)

@router.get("/returns", response_class=HTMLResponse)
def returns_index(request: Request, user: User = Depends(require_any_permission("view_returns", "create_return"))):
    with Session(engine) as s:
        sales = s.exec(select(Sale).order_by(desc(Sale.id)).limit(100)).all()
        rows = []
        for sale in sales:
            items = s.exec(select(SaleItem).where(SaleItem.sale_id == sale.id)).all()
            returned_total = 0
            for item in items:
                val = s.exec(select(func.coalesce(func.sum(SaleReturnItem.quantity), 0))
                             .where(SaleReturnItem.sale_item_id == item.id)).one()
                returned_total += int(val or 0)
            rows.append({
                "id": sale.id,
                "created_at": sale.created_at,
                "items_summary": "، ".join(f"{it.quantity}× {it.product_name}" for it in items),
                "total": max(0, sum(
                    int(it.final_line_total) if getattr(it, "final_line_total", None) is not None
                    else it.final_unit_price * it.quantity - int(getattr(it, "discount_total", 0) or 0) - int(getattr(it, "invoice_discount_share", 0) or 0)
                    for it in items
                )),
                "returned_quantity": returned_total,
            })
    return render(request, "returns.html", sales=rows)

@router.get("/sales/{sale_id}/returns", response_class=HTMLResponse)
def sale_returns_page(sale_id: int, request: Request,
                      user: User = Depends(require_any_permission("view_returns", "create_return"))):
    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")
        settings = s.exec(select(StoreSettings)).first()
        deduction_percent = max(0, min(100, int(settings.return_deduction_percent or 0))) if settings else 15
        items = s.exec(select(SaleItem).where(SaleItem.sale_id == sale_id).order_by(SaleItem.id)).all()
        item_rows = []
        item_by_id = {it.id: it for it in items}
        for item in items:
            returned = s.exec(select(func.coalesce(func.sum(SaleReturnItem.quantity), 0))
                              .where(SaleReturnItem.sale_item_id == item.id)).one()
            returned_qty = int(returned or 0)
            product = s.get(Product, item.product_id) if item.product_id else None
            payable_total = (int(item.final_line_total) if getattr(item, "final_line_total", None) is not None
                             else item.final_unit_price * item.quantity - int(getattr(item, "discount_total", 0) or 0)
                                  - int(getattr(item, "invoice_discount_share", 0) or 0))
            item_rows.append({
                "item": item,
                "returned_qty": returned_qty,
                "remaining_qty": max(0, item.quantity - returned_qty),
                "payable_total": max(0, payable_total),
                "can_restock": bool(product),
            })

        return_rows = []
        previous_returns = s.exec(select(SaleReturn).where(SaleReturn.sale_id == sale_id)
                                  .order_by(desc(SaleReturn.created_at))).all()
        for ret in previous_returns:
            actor = s.get(User, ret.created_by_id) if ret.created_by_id else None
            details = []
            ret_items = s.exec(select(SaleReturnItem).where(SaleReturnItem.return_id == ret.id)).all()
            for ritem in ret_items:
                sale_item = item_by_id.get(ritem.sale_item_id) or s.get(SaleItem, ritem.sale_item_id)
                details.append({
                    "name": sale_item.product_name if sale_item else "قلم حذف‌شده",
                    "quantity": ritem.quantity,
                    "restock_quantity": ritem.restock_quantity,
                    "refund_amount": ritem.refund_amount,
                    "deduction_percent": ritem.deduction_percent,
                })
            return_rows.append({
                "id": ret.id,
                "created_at": ret.created_at,
                "total_refund": ret.total_refund,
                "note": ret.note,
                "refund_method": ret.refund_method,
                "approved_at": ret.approved_at,
                "actor": actor.username if actor else "-",
                "items": details,
            })
    return render(request, "sale_returns.html", sale=sale, item_rows=item_rows,
                  return_rows=return_rows, deduction_percent=deduction_percent,
                  can_create_return=user.has_permission("create_return"))

@router.post("/api/sales/{sale_id}/returns")
async def create_sale_return(sale_id: int, request: Request,
                             user: User = Depends(require_permission("create_return"))):
    verify_csrf_header(request)
    body = await request.json()
    if not body.get("accepted_by_seller"):
        raise HTTPException(400, "ثبت مرجوعی باید توسط فروشنده تأیید شود")
    raw_items = body.get("items") or []
    if not raw_items:
        raise HTTPException(400, "حداقل یک قلم برای مرجوعی انتخاب کنید")

    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")
        settings = s.exec(select(StoreSettings)).first()
        deduction_percent = max(0, min(100, int(settings.return_deduction_percent or 0))) if settings else 15

        prepared = []
        seen_item_ids = set()
        for raw in raw_items:
            try:
                sale_item_id = int(raw.get("sale_item_id"))
                qty = int(raw.get("quantity", 0))
                restock_qty = int(raw.get("restock_quantity", 0))
                refund_amount = int(raw.get("refund_amount", 0))
            except (ValueError, TypeError):
                raise HTTPException(400, "اطلاعات یکی از اقلام مرجوعی نامعتبر است")
            if sale_item_id in seen_item_ids:
                raise HTTPException(400, "یک قلم در درخواست مرجوعی تکرار شده است")
            seen_item_ids.add(sale_item_id)
            if qty < 1 or restock_qty < 0 or restock_qty > qty or refund_amount < 0:
                raise HTTPException(400, "تعداد یا مبلغ مرجوعی نامعتبر است")

            item = s.get(SaleItem, sale_item_id)
            if not item or item.sale_id != sale_id:
                raise HTTPException(400, "قلم انتخاب‌شده متعلق به این فاکتور نیست")
            already_returned = s.exec(select(func.coalesce(func.sum(SaleReturnItem.quantity), 0))
                                      .where(SaleReturnItem.sale_item_id == sale_item_id)).one()
            remaining_qty = item.quantity - int(already_returned or 0)
            if qty > remaining_qty:
                raise HTTPException(400, f"از «{item.product_name}» فقط {max(0, remaining_qty)} عدد باقی مانده که مرجوع نشده است")

            product = s.get(Product, item.product_id) if item.product_id else None
            if restock_qty and not product:
                raise HTTPException(400, f"برای «{item.product_name}» محصول انباری متناظر وجود ندارد")

            line_payable = (int(item.final_line_total) if getattr(item, "final_line_total", None) is not None
                            else int(item.final_unit_price or 0) * item.quantity
                                 - int(getattr(item, "discount_total", 0) or 0)
                                 - int(getattr(item, "invoice_discount_share", 0) or 0))
            already_qty = int(already_returned or 0)
            before_amount = (max(0, line_payable) * already_qty) // max(1, item.quantity)
            after_amount = (max(0, line_payable) * (already_qty + qty)) // max(1, item.quantity)
            returned_basis_amount = max(0, after_amount - before_amount)
            suggested_refund = (returned_basis_amount * (100 - deduction_percent) + 50) // 100
            prepared.append({
                "item": item,
                "product": product,
                "quantity": qty,
                "restock_quantity": restock_qty,
                "suggested_refund_amount": suggested_refund,
                "refund_amount": refund_amount,
            })

        note = str(body.get("note", "")).strip()[:1000] or None
        return_record = SaleReturn(
            sale_id=sale_id,
            total_refund=sum(row["refund_amount"] for row in prepared),
            note=note,
            accepted_by_seller=True,
            created_by_id=user.id,
        )
        s.add(return_record)
        s.flush()

        for row in prepared:
            item = row["item"]
            s.add(SaleReturnItem(
                return_id=return_record.id,
                sale_item_id=item.id,
                quantity=row["quantity"],
                restock_quantity=row["restock_quantity"],
                deduction_percent=deduction_percent,
                suggested_refund_amount=row["suggested_refund_amount"],
                refund_amount=row["refund_amount"],
            ))
            if row["restock_quantity"]:
                product = row["product"]
                s.exec(
                    sa_update(Product).where(Product.id == product.id).values(
                        stock_quantity=Product.stock_quantity + row["restock_quantity"],
                        updated_at=utcnow(), updated_by_id=user.id,
                    ).execution_options(synchronize_session=False)
                )
                s.refresh(product)
                s.add(InventoryMovement(
                    product_id=product.id,
                    quantity_change=row["restock_quantity"],
                    reason="sale_return", reference_type="sale_return",
                    reference_id=return_record.id,
                    note=f"برگشت {row['restock_quantity']} عدد از فاکتور {sale_id}",
                    created_by_id=user.id,
                ))
        s.commit()
        return_id = return_record.id
        total_refund = return_record.total_refund

    write_audit(engine, request, "sale.return", user=user, target_type="sale", target_id=sale_id,
                metadata_json=json.dumps({"return_id": return_id, "total_refund": total_refund,
                                          "items_count": len(prepared)}, ensure_ascii=False))
    return {"ok": True, "return_id": return_id, "total_refund": total_refund,
            "redirect": f"/sales/{sale_id}/returns"}

@router.get("/sales/{sale_id}", response_class=HTMLResponse)
def sale_detail(sale_id: int, request: Request, user: User = Depends(require_any_permission("view_sales", "edit_sale", "view_invoice"))):
    can_edit_sale = user.has_permission("edit_sale")
    if not (can_edit_sale or user.has_permission("view_sales") or user.has_permission("view_invoice")):
        raise HTTPException(403, "دسترسی مشاهده این فاکتور را ندارید")
    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")
        data = _enrich_sale(s, sale)
        sale_columns = _get_columns(s, scope="sale")
        item_columns = _get_columns(s, scope="item")
        cols_by_id = {c.id: c.name for c in sale_columns}
        sale_values_map = {str(v.column_id): v.value for v in data["sale_values"]}
        item_values = {}
        for item in data["items"]:
            values = s.exec(select(SaleItemValue).where(SaleItemValue.item_id == item.id)).all()
            item_values[item.id] = {str(v.column_id): v.value for v in values}
        has_returns = bool(s.exec(select(SaleReturn).where(SaleReturn.sale_id == sale_id)).first())
    return render(request, "sale_detail.html", data=data, cols_by_id=cols_by_id,
                  sale_columns=sale_columns, item_columns=item_columns,
                  item_values=item_values, sale_values_map=sale_values_map,
                  can_edit_sale=can_edit_sale, has_returns=has_returns)

@router.get("/invoice/{sale_id}", response_class=HTMLResponse)
def invoice_page(sale_id: int, request: Request,
                 user: User = Depends(require_permission("view_invoice"))):
    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")

        settings = s.exec(select(StoreSettings)).first()
        customer = s.get(Customer, sale.customer_id) if sale.customer_id else None
        items = s.exec(select(SaleItem).where(SaleItem.sale_id == sale_id)).all()
        sale_values = s.exec(select(SaleValue).where(SaleValue.sale_id == sale_id)).all()
        sale_cols = {c.id: c.name for c in _get_columns(s, scope="sale")}

        total_qty = sum(it.quantity for it in items)
        total_final = sum(
            int(it.final_line_total) if getattr(it, "final_line_total", None) is not None
            else it.final_unit_price * it.quantity - int(getattr(it, "discount_total", 0) or 0) - int(getattr(it, "invoice_discount_share", 0) or 0)
            for it in items
        )
        total_discount = sum(it.discount_per_unit * it.quantity + int(getattr(it, "discount_total", 0) or 0) for it in items) + int(getattr(sale, "discount_amount", 0) or 0)
        total_words = number_to_persian(total_final) + " تومان" if total_final else ""

        # فیلدهای محرمانه که نباید روی فاکتور ظاهر شوند
        # فیلدهای محرمانه (جنسیت، سن، قد) نباید روی فاکتور ظاهر شوند
        def is_confidential(name: str) -> bool:
            n = (name or "").strip()
            return any(k in n for k in ("جنسیت", "سن", "قد"))
        extras = [
            {"name": sale_cols.get(v.column_id, "?"), "value": v.value}
            for v in sale_values
            if not is_confidential(sale_cols.get(v.column_id, ""))
        ]

        item_count = len(items)
        # تخفیف‌های واحد و ردیف (بدون تخفیف کل فاکتور)
        line_discounts = sum(
            int(it.discount_per_unit or 0) * int(it.quantity or 0) + int(getattr(it, "discount_total", 0) or 0)
            for it in items
        )
        invoice_discount = int(getattr(sale, "discount_amount", 0) or 0)
        jalali_date = format_jalali_tehran(sale.created_at)
        paper_size = (settings.paper_size if settings and getattr(settings, "paper_size", None) else "A5")

    return render(request, "invoice.html",
                  sale=sale, customer=customer, items=items, extras=extras, settings=settings,
                  total_qty=total_qty, total_final=total_final,
                  cash_paid=getattr(sale, "cash_paid", None), wallet_paid=int(getattr(sale, "wallet_paid", 0) or 0),
                  total_discount=total_discount, total_words=total_words,
                  item_count=item_count, line_discounts=line_discounts,
                  invoice_discount=invoice_discount, jalali_date=jalali_date,
                  paper_size=paper_size)

@router.post("/api/sales/query")
async def sales_query(request: Request, user: User = Depends(require_permission("view_sales"))):
    verify_csrf_header(request)
    body = await request.json()
    ids = _query_sale_ids(body)
    with Session(engine) as s:
        result = []
        for sid in ids[:200]:
            sale = s.get(Sale, sid)
            if not sale:
                continue
            data = _enrich_sale(s, sale)
            result.append({
                "sale_id": sale.id,
                "created_at": sale.created_at.isoformat(),
                "items_summary": "، ".join(f"{it.quantity}× {it.product_name}" for it in data["items"]),
                "total_qty": data["total_qty"],
                "total_final": data["total_final"],
                "total_discount": data["total_discount"],
            })
    return result

@router.post("/api/sales/export.csv")
async def sales_export_csv(request: Request, user: User = Depends(require_permission("export_sales"))):
    verify_csrf_header(request)
    body = await request.json()
    headers, rows = _sales_export_dataset(body)
    return export_response(headers, rows, "sales", "csv", sheet_name="فروش‌ها")

@router.post("/api/sales/export.xlsx")
async def sales_export_xlsx(request: Request, user: User = Depends(require_permission("export_sales"))):
    verify_csrf_header(request)
    body = await request.json()
    headers, rows = _sales_export_dataset(body)
    return export_response(headers, rows, "sales", "xlsx", sheet_name="فروش‌ها")

@router.post("/api/sale/invoice")
async def create_invoice(request: Request, user: User = Depends(require_user)):
    verify_csrf_header(request)
    body = await request.json()

    source = body.get("source", "quick")
    if source not in ("quick", "full"):
        source = "quick"
    needed = "quick_sale" if source == "quick" else "full_sale"
    if not user.has_permission(needed):
        raise HTTPException(403, "دسترسی به این فرم را ندارید")

    raw_items = body.get("items") or []
    if not raw_items:
        raise HTTPException(400, "سبد خرید خالی است")

    sale_values_in = body.get("sale_values") or {}
    try:
        invoice_discount_amount = int(body.get("invoice_discount_amount", 0) or 0)
    except (ValueError, TypeError):
        raise HTTPException(400, "تخفیف کل فاکتور نامعتبر است")
    if invoice_discount_amount < 0:
        raise HTTPException(400, "تخفیف کل فاکتور نمی‌تواند منفی باشد")
    edited = bool(body.get("datetime_edited", False))
    created_at_str = body.get("created_at")
    if edited and created_at_str:
        try:
            created_at = datetime.fromisoformat(created_at_str.replace("Z", ""))
            if created_at.tzinfo is not None:
                created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
        except (ValueError, TypeError):
            raise HTTPException(400, "تاریخ نامعتبر")
    else:
        created_at = utcnow()

    customer_id_raw = body.get("customer_id")
    try:
        customer_id = int(customer_id_raw) if customer_id_raw not in (None, "", 0, "0") else None
    except (ValueError, TypeError):
        raise HTTPException(400, "مشتری انتخاب‌شده نامعتبر است")

    validated = []
    stock_warnings = []
    wallet_customer_name = None
    with Session(engine) as s:
        customer = s.get(Customer, customer_id) if customer_id is not None else None
        if customer_id is not None and (not customer or not customer.is_active):
            raise HTTPException(400, "مشتری پیدا نشد یا غیرفعال است")
        all_columns = _get_columns(s)
        sale_cols = {c.id: c for c in all_columns if c.scope == "sale"}
        item_cols = {c.id: c for c in all_columns if c.scope == "item"}

        for c in sale_cols.values():
            if c.required and not str(sale_values_in.get(str(c.id), "")).strip():
                raise HTTPException(400, f"فیلد «{c.name}» الزامی است")

        products_by_id = {}
        quantities_by_product = {}
        for raw in raw_items:
            try:
                pid = raw.get("product_id")
                pid = int(pid) if pid else None
                qty = int(raw.get("quantity", 1))
                manual = int(raw.get("manual_unit_price", 0))
                discount = int(raw.get("discount_per_unit", 0))
                line_discount = int(raw.get("discount_total", 0) or 0)
                db_price_override = raw.get("db_unit_price", None)
                db_price_override = int(db_price_override) if db_price_override not in (None, "") else None
            except (ValueError, TypeError):
                raise HTTPException(400, "اطلاعات یکی از اقلام نامعتبر است")

            if qty < 1:
                raise HTTPException(400, "تعداد باید حداقل ۱ باشد")
            if manual < 0 or discount < 0 or line_discount < 0 or (db_price_override is not None and db_price_override < 0):
                raise HTTPException(400, "قیمت و تخفیف نمی‌توانند منفی باشند")
            if discount > manual:
                raise HTTPException(400, "تخفیف هر واحد بیشتر از قیمت است")
            line_base_before_global = (manual - discount) * qty
            if line_discount > line_base_before_global:
                raise HTTPException(400, "تخفیف کل ردیف بیشتر از مبلغ همان ردیف است")

            product = None
            db_price = None
            purchase_price = None
            pname = ""
            if pid:
                product = products_by_id.get(pid) or s.get(Product, pid)
                if not product or not product.is_active:
                    raise HTTPException(400, f"محصول #{pid} یافت نشد یا غیرفعال است")
                products_by_id[pid] = product
                # db_unit_price and product_name are invoice snapshots; editing them
                # must never modify the master product record.
                db_price = db_price_override if "db_unit_price" in raw else product.price
                purchase_price = product.purchase_price
                pname = str(raw.get("product_name") or product.name).strip()
                if not pname:
                    raise HTTPException(400, "نام کالا نمی‌تواند خالی باشد")
                quantities_by_product[pid] = quantities_by_product.get(pid, 0) + qty
            else:
                # Ad-hoc items are intentionally allowed and do not affect inventory
                pname = str(raw.get("product_name", "")).strip()
                db_price = db_price_override
                if not pname:
                    raise HTTPException(400, "نام کالا نمی‌تواند خالی باشد")

            final = manual - discount
            custom = {}
            for cid_str, value in (raw.get("custom_values") or {}).items():
                try:
                    cid = int(cid_str)
                except (ValueError, TypeError):
                    continue
                if cid in item_cols and str(value).strip():
                    custom[cid] = str(value).strip()
            for cid, col in item_cols.items():
                if col.required and not custom.get(cid):
                    raise HTTPException(400, f"فیلد «{col.name}» برای «{pname}» الزامی است")

            validated.append({
                "product_id": pid,
                "product_name": pname,
                "quantity": qty,
                "db_unit_price": db_price,
                "purchase_unit_price": purchase_price,
                "inventory_deducted": bool(product),
                "manual_unit_price": manual,
                "discount_per_unit": discount,
                "discount_total": line_discount,
                "final_unit_price": final,
                "custom_values": custom,
            })


        line_amounts = [max(0, v["final_unit_price"] * v["quantity"] - v["discount_total"]) for v in validated]
        subtotal_after_item_discounts = sum(line_amounts)
        if invoice_discount_amount > subtotal_after_item_discounts:
            raise HTTPException(400, "تخفیف کل فاکتور بیشتر از مبلغ سبد خرید است")
        allocations = [0] * len(validated)
        if invoice_discount_amount and subtotal_after_item_discounts:
            remainders = []
            for index, line_amount in enumerate(line_amounts):
                numerator = invoice_discount_amount * line_amount
                allocations[index] = numerator // subtotal_after_item_discounts
                remainders.append((numerator % subtotal_after_item_discounts, index))
            leftover = invoice_discount_amount - sum(allocations)
            for _, index in sorted(remainders, reverse=True)[:leftover]:
                allocations[index] += 1
        for index, values in enumerate(validated):
            values["invoice_discount_share"] = allocations[index]
            values["final_line_total"] = max(0, line_amounts[index] - allocations[index])

        payable_total = max(0, subtotal_after_item_discounts - invoice_discount_amount)
        payment_method = str(body.get("payment_method", "cash")).strip().lower()
        if payment_method not in ("cash", "wallet", "mixed"):
            raise HTTPException(400, "روش پرداخت نامعتبر است")
        try:
            requested_cash = int(str(body.get("cash_paid", 0) or 0).replace(",", "").strip())
            requested_wallet = int(str(body.get("wallet_paid", 0) or 0).replace(",", "").strip())
        except (ValueError, TypeError):
            raise HTTPException(400, "مبلغ پرداخت نامعتبر است")
        if payment_method == "cash":
            cash_paid, wallet_paid = payable_total, 0
        elif payment_method == "wallet":
            cash_paid, wallet_paid = 0, payable_total
        else:
            cash_paid, wallet_paid = requested_cash, requested_wallet
        if cash_paid < 0 or wallet_paid < 0 or cash_paid + wallet_paid != payable_total:
            raise HTTPException(400, "مجموع پرداخت نقدی و کیف پول باید دقیقاً برابر مبلغ فاکتور باشد")
        if wallet_paid > 0 and not customer:
            raise HTTPException(400, "برای پرداخت از کیف پول، ابتدا مشتری را انتخاب کنید")
        wallet_balance_before = _wallet_balance(s, customer.id) if customer and wallet_paid > 0 else 0
        wallet_balance_after = wallet_balance_before - wallet_paid if customer and wallet_paid > 0 else wallet_balance_before
        wallet_negative_warning = bool(wallet_paid > 0 and wallet_balance_after < 0)
        wallet_customer_name = customer.full_name if customer and wallet_paid else None

        # The invoice, wallet entry and stock updates are committed as one transaction
        sale = Sale(created_at=created_at, created_by_id=user.id,
                    discount_amount=invoice_discount_amount, customer_id=customer.id if customer else None,
                    cash_paid=cash_paid, wallet_paid=wallet_paid)
        s.add(sale)
        s.flush()
        sale_id = sale.id
        if wallet_paid > 0 and customer:
            s.add(WalletTransaction(
                customer_id=customer.id, amount=-wallet_paid, kind="sale_payment",
                reference_type="sale", reference_id=sale_id,
                note=f"پرداخت کیف پول بابت فاکتور {sale_id}", created_by_id=user.id,
            ))

        for values in validated:
            custom = values.pop("custom_values", {})
            item = SaleItem(sale_id=sale_id, **values)
            s.add(item)
            s.flush()
            for cid, value in custom.items():
                s.add(SaleItemValue(item_id=item.id, column_id=cid, value=value))

        for pid, sold_qty in quantities_by_product.items():
            product = products_by_id[pid]
            # Use an atomic SQL arithmetic update so simultaneous sales cannot overwrite
            # each other's stock deductions
            s.exec(
                sa_update(Product).where(Product.id == pid).values(
                    stock_quantity=Product.stock_quantity - sold_qty,
                    updated_at=utcnow(), updated_by_id=user.id,
                ).execution_options(synchronize_session=False)
            )
            s.refresh(product)
            new_stock = int(product.stock_quantity or 0)
            previous_stock = new_stock + sold_qty
            s.add(InventoryMovement(
                product_id=pid, quantity_change=-sold_qty,
                reason="sale", reference_type="sale", reference_id=sale_id,
                note=f"فروش فاکتور شماره {sale_id}", created_by_id=user.id,
            ))
            if new_stock < 0:
                stock_warnings.append({
                    "product_name": product.name,
                    "previous_stock": previous_stock,
                    "sold_quantity": sold_qty,
                    "new_stock": new_stock,
                })

        for cid_str, value in sale_values_in.items():
            try:
                cid = int(cid_str)
            except (ValueError, TypeError):
                continue
            text_value = str(value).strip()
            if cid in sale_cols and text_value:
                s.add(SaleValue(sale_id=sale_id, column_id=cid, value=text_value))
        s.commit()

    total_discount = (sum(v["discount_per_unit"] * v["quantity"] + v["discount_total"] for v in validated)
                      + invoice_discount_amount)
    write_audit(engine, request, "sale.create_invoice", user=user,
                target_type="sale", target_id=sale_id,
                metadata_json=json.dumps({
                    "items_count": len(validated),
                    "total_discount": total_discount,
                    "customer_id": customer_id,
                    "cash_paid": cash_paid,
                    "wallet_paid": wallet_paid,
                    "wallet_balance_after": wallet_balance_after if wallet_paid else None,
                    "stock_warnings": stock_warnings,
                }, ensure_ascii=False))
    if edited:
        write_audit(engine, request, "sale.datetime_edited", user=user,
                    target_type="sale", target_id=sale_id,
                    metadata_json=json.dumps({"created_at": created_at.isoformat()}, ensure_ascii=False))
    if total_discount > 0:
        write_audit(engine, request, "sale.discount_given", user=user,
                    target_type="sale", target_id=sale_id,
                    metadata_json=json.dumps({"total_discount": total_discount}, ensure_ascii=False))

    return {
        "sale_id": sale_id,
        "redirect": f"/{source}",
        "invoice_url": f"/invoice/{sale_id}",
        "stock_warnings": stock_warnings,
        "wallet_warning": wallet_negative_warning,
        "wallet_balance_after": wallet_balance_after if wallet_paid else None,
        "wallet_customer": wallet_customer_name,
    }

@router.post("/api/sales/{sale_id}/edit")
async def edit_sale_invoice(sale_id: int, request: Request, user: User = Depends(require_permission("edit_sale"))):
    verify_csrf_header(request)

    body = await request.json()
    customer_id_raw = body.get("customer_id")
    try:
        requested_customer_id = int(customer_id_raw) if customer_id_raw not in (None, "", 0, "0") else None
    except (ValueError, TypeError):
        raise HTTPException(400, "مشتری انتخاب‌شده نامعتبر است")
    raw_items = body.get("items") or []
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(400, "فاکتور باید حداقل یک قلم داشته باشد")
    try:
        invoice_discount_amount = int(body.get("invoice_discount_amount", 0) or 0)
    except (ValueError, TypeError):
        raise HTTPException(400, "تخفیف کل فاکتور نامعتبر است")
    if invoice_discount_amount < 0:
        raise HTTPException(400, "تخفیف کل فاکتور نمی‌تواند منفی باشد")

    stock_adjustments = []
    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")
        old_customer_id = sale.customer_id
        new_customer = s.get(Customer, requested_customer_id) if requested_customer_id else None
        if requested_customer_id is not None and not new_customer:
            raise HTTPException(400, "مشتری انتخاب‌شده پیدا نشد")
        if requested_customer_id != old_customer_id and new_customer and not new_customer.is_active:
            raise HTTPException(400, "امکان اتصال فاکتور به مشتری غیرفعال وجود ندارد")
        # Editing after a return would invalidate the historical return quantities/refunds
        if s.exec(select(SaleReturn).where(SaleReturn.sale_id == sale_id)).first():
            raise HTTPException(400, "این فاکتور مرجوعی ثبت‌شده دارد و برای حفظ سوابق مرجوعی قابل ویرایش نیست")

        existing_items = s.exec(select(SaleItem).where(SaleItem.sale_id == sale_id).order_by(SaleItem.id)).all()
        existing_by_id = {int(it.id): it for it in existing_items}
        sale_columns = {c.id: c for c in _get_columns(s, scope="sale")}
        item_columns = {c.id: c for c in _get_columns(s, scope="item")}

        sale_values_in = body.get("sale_values") or {}
        for cid, col in sale_columns.items():
            if col.required and not str(sale_values_in.get(str(cid), "")).strip():
                raise HTTPException(400, f"فیلد «{col.name}» الزامی است")

        prepared = []
        seen_ids = set()
        old_stock_by_product = {}
        new_stock_by_product = {}
        for old in existing_items:
            if old.product_id and old.inventory_deducted:
                old_stock_by_product[old.product_id] = old_stock_by_product.get(old.product_id, 0) + int(old.quantity or 0)

        for raw in raw_items:
            try:
                item_id = int(raw.get("item_id"))
                qty = int(raw.get("quantity", 1))
                manual = int(raw.get("manual_unit_price", 0))
                discount = int(raw.get("discount_per_unit", 0))
                line_discount = int(raw.get("discount_total", 0) or 0)
                db_raw = raw.get("db_unit_price")
                db_price = int(db_raw) if db_raw not in (None, "") else None
            except (ValueError, TypeError):
                raise HTTPException(400, "اطلاعات یکی از اقلام نامعتبر است")
            if item_id not in existing_by_id or item_id in seen_ids:
                raise HTTPException(400, "یکی از اقلام متعلق به این فاکتور نیست یا تکراری است")
            seen_ids.add(item_id)
            old = existing_by_id[item_id]
            name = str(raw.get("product_name", old.product_name)).strip()
            if not name:
                raise HTTPException(400, "نام کالا نمی‌تواند خالی باشد")
            if qty < 1:
                raise HTTPException(400, "تعداد باید حداقل ۱ باشد")
            if manual < 0 or discount < 0 or line_discount < 0 or (db_price is not None and db_price < 0):
                raise HTTPException(400, "قیمت و تخفیف نمی‌توانند منفی باشند")
            if discount > manual:
                raise HTTPException(400, "تخفیف هر واحد بیشتر از قیمت است")
            final_unit = manual - discount
            if line_discount > final_unit * qty:
                raise HTTPException(400, "تخفیف کل ردیف بیشتر از مبلغ همان ردیف است")

            custom_in = raw.get("custom_values") or {}
            custom = {}
            for cid_raw, value in custom_in.items():
                try:
                    cid = int(cid_raw)
                except (ValueError, TypeError):
                    continue
                if cid in item_columns and str(value).strip():
                    custom[cid] = str(value).strip()
            for cid, col in item_columns.items():
                if col.required and not custom.get(cid):
                    raise HTTPException(400, f"فیلد «{col.name}» برای «{name}» الزامی است")

            if old.product_id and old.inventory_deducted:
                new_stock_by_product[old.product_id] = new_stock_by_product.get(old.product_id, 0) + qty
            prepared.append({
                "item": old, "product_name": name, "quantity": qty,
                "db_unit_price": db_price, "manual_unit_price": manual,
                "discount_per_unit": discount, "discount_total": line_discount,
                "final_unit_price": final_unit, "custom_values": custom,
            })

        # Omitted rows are removed; their linked stock is returned below
        for old in existing_items:
            if int(old.id) not in seen_ids:
                values = s.exec(select(SaleItemValue).where(SaleItemValue.item_id == old.id)).all()
                for value in values:
                    s.delete(value)
                s.delete(old)

        line_amounts = [max(0, row["final_unit_price"] * row["quantity"] - row["discount_total"])
                        for row in prepared]
        subtotal_after_item_discounts = sum(line_amounts)
        if invoice_discount_amount > subtotal_after_item_discounts:
            raise HTTPException(400, "تخفیف کل فاکتور بیشتر از مبلغ سبد خرید است")
        allocations = [0] * len(prepared)
        if invoice_discount_amount and subtotal_after_item_discounts:
            remainders = []
            for index, line_amount in enumerate(line_amounts):
                numerator = invoice_discount_amount * line_amount
                allocations[index] = numerator // subtotal_after_item_discounts
                remainders.append((numerator % subtotal_after_item_discounts, index))
            leftover = invoice_discount_amount - sum(allocations)
            for _, index in sorted(remainders, reverse=True)[:leftover]:
                allocations[index] += 1

        for index, row in enumerate(prepared):
            item = row["item"]
            item.product_name = row["product_name"]
            item.quantity = row["quantity"]
            item.db_unit_price = row["db_unit_price"]
            item.manual_unit_price = row["manual_unit_price"]
            item.discount_per_unit = row["discount_per_unit"]
            item.discount_total = row["discount_total"]
            item.final_unit_price = row["final_unit_price"]
            item.invoice_discount_share = allocations[index]
            item.final_line_total = max(0, line_amounts[index] - allocations[index])
            old_values = s.exec(select(SaleItemValue).where(SaleItemValue.item_id == item.id)).all()
            for old_value in old_values:
                s.delete(old_value)
            for cid, value in row["custom_values"].items():
                s.add(SaleItemValue(item_id=item.id, column_id=cid, value=value))

        # Reconcile stock using append-only inventory movements
        for pid in set(old_stock_by_product) | set(new_stock_by_product):
            old_qty = old_stock_by_product.get(pid, 0)
            new_qty = new_stock_by_product.get(pid, 0)
            sold_delta = new_qty - old_qty
            if sold_delta:
                product = s.get(Product, pid)
                if product:
                    s.exec(
                        sa_update(Product).where(Product.id == pid).values(
                            stock_quantity=Product.stock_quantity - sold_delta,
                            updated_at=utcnow(), updated_by_id=user.id,
                        ).execution_options(synchronize_session=False)
                    )
                    s.refresh(product)
                    movement_delta = -sold_delta
                    s.add(InventoryMovement(
                        product_id=pid, quantity_change=movement_delta,
                        reason="sale_edited", reference_type="sale", reference_id=sale_id,
                        note=f"اصلاح موجودی بابت ویرایش فاکتور {sale_id}", created_by_id=user.id,
                    ))
                    if product.stock_quantity < 0:
                        stock_adjustments.append({"product_name": product.name, "new_stock": int(product.stock_quantity)})

        sale.discount_amount = invoice_discount_amount
        payable_total = max(0, subtotal_after_item_discounts - invoice_discount_amount)
        old_wallet_paid = int(getattr(sale, "wallet_paid", 0) or 0)
        new_wallet_paid = min(old_wallet_paid, payable_total)
        customer_changed = requested_customer_id != old_customer_id
        if new_wallet_paid > 0 and requested_customer_id is None:
            raise HTTPException(400, "برای فاکتوری که پرداخت کیف پول دارد، باید مشتری متصل باشد")

        if customer_changed:
            # Keep the wallet ledger append-only: reverse the old customer's historical
            # debit, then apply the still-valid wallet payment to the newly selected customer
            if old_wallet_paid > 0 and old_customer_id is None:
                raise HTTPException(400, "این فاکتور پرداخت کیف پول دارد اما مشتری قبلی آن مشخص نیست؛ ابتدا سوابق باید بررسی شود")
            if old_wallet_paid > 0 and old_customer_id is not None:
                s.add(WalletTransaction(
                    customer_id=old_customer_id, amount=old_wallet_paid,
                    kind="sale_edit_customer_transfer", reference_type="sale", reference_id=sale_id,
                    note=f"برگشت اصلاحی پرداخت کیف پول بابت تغییر مشتری فاکتور {sale_id}",
                    created_by_id=user.id,
                ))
            if new_wallet_paid > 0 and requested_customer_id is not None:
                s.add(WalletTransaction(
                    customer_id=requested_customer_id, amount=-new_wallet_paid,
                    kind="sale_edit_customer_transfer", reference_type="sale", reference_id=sale_id,
                    note=f"ثبت اصلاحی پرداخت کیف پول بابت اتصال فاکتور {sale_id}",
                    created_by_id=user.id,
                ))
            sale.customer_id = requested_customer_id
        elif old_wallet_paid != new_wallet_paid:
            if not sale.customer_id:
                raise HTTPException(400, "این فاکتور پرداخت کیف پول دارد اما مشتری متصل ندارد؛ ابتدا سوابق آن باید بررسی شود")
            # Preserve the existing wallet ledger: append only the difference
            s.add(WalletTransaction(
                customer_id=sale.customer_id,
                amount=old_wallet_paid - new_wallet_paid,
                kind="sale_edit_adjustment", reference_type="sale", reference_id=sale_id,
                note=f"تعدیل پرداخت کیف پول بابت ویرایش فاکتور {sale_id}",
                created_by_id=user.id,
            ))
        sale.wallet_paid = new_wallet_paid
        if sale.cash_paid is not None or new_wallet_paid > 0:
            sale.cash_paid = payable_total - new_wallet_paid

        old_sale_values = s.exec(select(SaleValue).where(SaleValue.sale_id == sale_id)).all()
        for old_value in old_sale_values:
            s.delete(old_value)
        for cid_raw, value in sale_values_in.items():
            try:
                cid = int(cid_raw)
            except (ValueError, TypeError):
                continue
            text_value = str(value).strip()
            if cid in sale_columns and text_value:
                s.add(SaleValue(sale_id=sale_id, column_id=cid, value=text_value))

        s.commit()

    write_audit(engine, request, "sale.edit_invoice", user=user,
                target_type="sale", target_id=sale_id,
                metadata_json=json.dumps({
                    "items_count": len(prepared),
                    "invoice_discount": invoice_discount_amount,
                    "wallet_paid": new_wallet_paid,
                    "old_customer_id": old_customer_id,
                    "new_customer_id": requested_customer_id,
                    "customer_changed": customer_changed,
                    "stock_adjustments": stock_adjustments,
                }, ensure_ascii=False))
    return {"ok": True, "redirect": f"/sales/{sale_id}", "invoice_url": f"/invoice/{sale_id}",
            "stock_warnings": stock_adjustments}

@router.post("/api/sale/delete")
async def delete_sale(request: Request, user: User = Depends(require_permission("delete_sale"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    try:
        sid = int(str(form.get("sale_id")))
    except (ValueError, TypeError):
        raise HTTPException(400, "شناسه فروش نامعتبر است")

    with Session(engine) as s:
        sale = s.get(Sale, sid)
        if not sale:
            raise HTTPException(404, "فروش پیدا نشد")
        if s.exec(select(SaleReturn).where(SaleReturn.sale_id == sid)).first():
            raise HTTPException(400, "برای فاکتوری که مرجوعی ثبت‌شده دارد، حذف انجام نمی‌شود")

        wallet_paid_for_sale = int(getattr(sale, "wallet_paid", 0) or 0)
        refund_wallet_on_delete = str(form.get("refund_wallet", "")).lower() in ("on", "1", "true", "yes")
        if wallet_paid_for_sale > 0 and not user.is_owner():
            raise HTTPException(403, "حذف فاکتور پرداخت‌شده از کیف پول فقط با دسترسی مالک و تصمیم بازپرداخت ممکن است")
        if refund_wallet_on_delete and wallet_paid_for_sale > 0 and not sale.customer_id:
            raise HTTPException(400, "این فاکتور مشتری متصل ندارد و بازپرداخت کیف پول ممکن نیست")

        items = s.exec(select(SaleItem).where(SaleItem.sale_id == sid)).all()
        item_ids = [it.id for it in items]
        item_values = []
        if item_ids:
            item_values = s.exec(
                select(SaleItemValue).where(SaleItemValue.item_id.in_(item_ids))  # type: ignore
            ).all()
        vals = s.exec(select(SaleValue).where(SaleValue.sale_id == sid)).all()

        backup = {
            "sale": {
                "id": sale.id,
                "created_at": sale.created_at.isoformat(),
                "created_by_id": sale.created_by_id,
                "note": sale.note,
                "discount_amount": int(getattr(sale, "discount_amount", 0) or 0),
                "customer_id": getattr(sale, "customer_id", None),
                "cash_paid": getattr(sale, "cash_paid", None),
                "wallet_paid": wallet_paid_for_sale,
                "wallet_refunded_on_delete": bool(refund_wallet_on_delete and wallet_paid_for_sale > 0),
            },
            "items": [
                {
                    "old_item_id": it.id,
                    "product_id": it.product_id,
                    "product_name": it.product_name,
                    "quantity": it.quantity,
                    "db_unit_price": it.db_unit_price,
                    "purchase_unit_price": it.purchase_unit_price,
                    "inventory_deducted": bool(it.inventory_deducted),
                    "manual_unit_price": it.manual_unit_price,
                    "discount_per_unit": it.discount_per_unit,
                    "discount_total": int(getattr(it, "discount_total", 0) or 0),
                    "invoice_discount_share": int(getattr(it, "invoice_discount_share", 0) or 0),
                    "final_line_total": getattr(it, "final_line_total", None),
                    "final_unit_price": it.final_unit_price,
                } for it in items
            ],
            "item_values": [
                {"item_id": iv.item_id, "column_id": iv.column_id, "value": iv.value}
                for iv in item_values
            ],
            "values": [{"column_id": v.column_id, "value": v.value} for v in vals],
        }
        s.add(DeletedSale(
            original_sale_id=sid,
            data_json=json.dumps(backup, ensure_ascii=False),
            deleted_by_id=user.id,
        ))
        if wallet_paid_for_sale > 0 and sale.customer_id:
            s.add(WalletTransaction(
                customer_id=sale.customer_id,
                amount=wallet_paid_for_sale if refund_wallet_on_delete else 0,
                kind="sale_delete_refund" if refund_wallet_on_delete else "sale_delete_no_refund",
                reference_type="sale", reference_id=sid,
                note=(f"بازپرداخت کیف پول بابت حذف فاکتور {sid}" if refund_wallet_on_delete
                      else f"حذف فاکتور {sid} بدون بازپرداخت مبلغ کیف پول"),
                created_by_id=user.id,
            ))

        # Put back stock only for sales made after inventory tracking was enabled
        for it in items:
            if it.inventory_deducted and it.product_id:
                product = s.get(Product, it.product_id)
                if product:
                    s.exec(
                        sa_update(Product).where(Product.id == product.id).values(
                            stock_quantity=Product.stock_quantity + it.quantity,
                            updated_at=utcnow(), updated_by_id=user.id,
                        ).execution_options(synchronize_session=False)
                    )
                    s.refresh(product)
                    s.add(InventoryMovement(
                        product_id=product.id, quantity_change=it.quantity,
                        reason="sale_deleted", reference_type="deleted_sale", reference_id=sid,
                        note=f"بازگشت موجودی بابت حذف فاکتور {sid}", created_by_id=user.id,
                    ))

        for iv in item_values:
            s.delete(iv)
        for it in items:
            s.delete(it)
        for value in vals:
            s.delete(value)
        s.delete(sale)
        s.commit()

    write_audit(engine, request, "sale.delete", user=user, target_type="sale", target_id=sid)
    return RedirectResponse("/sales", status_code=303)

