"""HTTP routes for the inventory domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    Category,
    CustomStockAlert,
    Depends,
    HTMLResponse,
    HTTPException,
    InventoryMovement,
    Product,
    RedirectResponse,
    Request,
    Session,
    StockEntry,
    StockEntryHistory,
    StockEntryItem,
    StoreSettings,
    Supplier,
    User,
    _has_later_stock_entry,
    _parse_stock_value,
    _rebase_next_stock_item_prices,
    _record_stock_price_history,
    _replace_product_categories,
    _rollback_stock_item_prices,
    _stock_entry_form_lines,
    _stock_entry_header,
    _stock_entry_history,
    _stock_entry_history_summary,
    _stock_entry_int,
    _stock_entry_snapshot,
    _tehran_datetime_input,
    _validate_category_ids,
    desc,
    engine,
    format_jalali_tehran,
    json,
    render,
    require_any_permission,
    require_permission,
    select,
    utcnow,
    verify_csrf,
    verify_csrf_header,
    write_audit,
)

router = APIRouter()

@router.get("/suppliers", response_class=HTMLResponse)
def suppliers_page(request: Request, user: User = Depends(require_any_permission(
    "view_suppliers", "create_supplier", "edit_supplier", "deactivate_supplier"
))):
    with Session(engine) as s:
        suppliers = s.exec(select(Supplier).order_by(Supplier.is_active.desc(), Supplier.name, Supplier.id)).all()
    return render(request, "suppliers.html", suppliers=suppliers,
                  can_view_suppliers=user.has_permission("view_suppliers"),
                  can_create_supplier=user.has_permission("create_supplier"),
                  can_edit_supplier=user.has_permission("edit_supplier"),
                  can_deactivate_supplier=user.has_permission("deactivate_supplier"))

@router.post("/api/suppliers/add")
async def add_supplier(request: Request, user: User = Depends(require_permission("create_supplier"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    name = str(form.get("name", "")).strip()[:180]
    if not name:
        raise HTTPException(400, "نام تأمین‌کننده الزامی است")
    with Session(engine) as s:
        supplier = Supplier(
            name=name,
            phone=str(form.get("phone", "")).strip()[:60] or None,
            address=str(form.get("address", "")).strip()[:1500] or None,
            notes=str(form.get("notes", "")).strip()[:3000] or None,
            created_by_id=user.id,
            updated_by_id=user.id,
        )
        s.add(supplier)
        s.commit()
        supplier_id = supplier.id
    write_audit(engine, request, "supplier.create", user=user, target_type="supplier", target_id=supplier_id,
                metadata_json=json.dumps({"name": name}, ensure_ascii=False))
    return RedirectResponse("/suppliers", status_code=303)

@router.post("/api/suppliers/{supplier_id}/update")
async def update_supplier(supplier_id: int, request: Request, user: User = Depends(require_permission("edit_supplier"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    name = str(form.get("name", "")).strip()[:180]
    if not name:
        raise HTTPException(400, "نام تأمین‌کننده الزامی است")
    with Session(engine) as s:
        supplier = s.get(Supplier, supplier_id)
        if not supplier:
            raise HTTPException(404, "تأمین‌کننده پیدا نشد")
        supplier.name = name
        supplier.phone = str(form.get("phone", "")).strip()[:60] or None
        supplier.address = str(form.get("address", "")).strip()[:1500] or None
        supplier.notes = str(form.get("notes", "")).strip()[:3000] or None
        supplier.updated_at = utcnow()
        supplier.updated_by_id = user.id
        s.add(supplier)
        s.commit()
    write_audit(engine, request, "supplier.update", user=user, target_type="supplier", target_id=supplier_id,
                metadata_json=json.dumps({"name": name}, ensure_ascii=False))
    return RedirectResponse("/suppliers", status_code=303)

@router.post("/api/suppliers/{supplier_id}/toggle-active")
async def toggle_supplier_active(supplier_id: int, request: Request,
                                 user: User = Depends(require_permission("deactivate_supplier"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        supplier = s.get(Supplier, supplier_id)
        if not supplier:
            raise HTTPException(404, "تأمین‌کننده پیدا نشد")
        supplier.is_active = not supplier.is_active
        supplier.updated_at = utcnow()
        supplier.updated_by_id = user.id
        s.add(supplier)
        s.commit()
        new_state = supplier.is_active
    write_audit(engine, request, "supplier.activate" if new_state else "supplier.deactivate",
                user=user, target_type="supplier", target_id=supplier_id)
    return RedirectResponse("/suppliers", status_code=303)

@router.get("/stock-entries", response_class=HTMLResponse)
def stock_entries_page(request: Request, supplier_id: int | None = None,
                       user: User = Depends(require_any_permission(
                           "view_stock_entries", "create_stock_entry", "edit_stock_entry",
                           "delete_stock_entry", "restore_stock_entry"
                       ))):
    entries, counts, totals = [], {}, {}
    can_list_entries = any(user.has_permission(key) for key in (
        "view_stock_entries", "edit_stock_entry", "delete_stock_entry", "restore_stock_entry"
    ))
    selected_supplier = None
    if can_list_entries:
        with Session(engine) as s:
            suppliers = s.exec(select(Supplier).order_by(Supplier.name)).all()
            query = select(StockEntry)
            if supplier_id:
                selected_supplier = s.get(Supplier, supplier_id)
                query = query.where(StockEntry.supplier_id == supplier_id)
            entries = s.exec(query.order_by(desc(StockEntry.received_at), desc(StockEntry.id))).all()
            for entry in entries:
                rows = s.exec(select(StockEntryItem).where(StockEntryItem.stock_entry_id == entry.id)).all()
                counts[entry.id] = len(rows)
                totals[entry.id] = sum(int(row.quantity or 0) * int(row.unit_purchase_price or 0) for row in rows)
    else:
        suppliers = []
    return render(request, "stock_entries.html", entries=entries, item_counts=counts, totals=totals,
                  suppliers=suppliers, selected_supplier_id=supplier_id,
                  selected_supplier=selected_supplier,
                  can_view_stock_entries=can_list_entries,
                  can_create_stock_entry=user.has_permission("create_stock_entry"),
                  can_edit_stock_entry=user.has_permission("edit_stock_entry"),
                  can_delete_stock_entry=user.has_permission("delete_stock_entry"),
                  can_restore_stock_entry=user.has_permission("restore_stock_entry"),
                  can_view_purchase_cost=user.has_permission("view_purchase_cost"),
                  format_tehran=format_jalali_tehran)

@router.get("/stock-entries/new", response_class=HTMLResponse)
def new_stock_entry_page(request: Request, user: User = Depends(require_permission("create_stock_entry"))):
    with Session(engine) as s:
        suppliers = s.exec(select(Supplier).where(Supplier.is_active == True).order_by(Supplier.name)).all()
        products = s.exec(select(Product).where(Product.is_active == True).order_by(Product.name)).all()
        categories = s.exec(select(Category).order_by(Category.name)).all()
    return render(request, "stock_entry_form.html", entry=None, entry_items=[], suppliers=suppliers,
                  products=products, categories=categories, is_edit=False,
                  received_at_input=_tehran_datetime_input(utcnow()), purchase_date_input="",
                  can_create_product=user.has_permission("create_product"),
                  can_view_purchase_cost=True)

@router.get("/stock-entries/{entry_id}/edit", response_class=HTMLResponse)
def edit_stock_entry_page(entry_id: int, request: Request,
                          user: User = Depends(require_permission("edit_stock_entry"))):
    with Session(engine) as s:
        entry = s.get(StockEntry, entry_id)
        if not entry or entry.is_deleted:
            raise HTTPException(404, "ورود کالا پیدا نشد یا حذف شده است")
        suppliers = s.exec(select(Supplier).where(Supplier.is_active == True).order_by(Supplier.name)).all()
        current_supplier = s.get(Supplier, entry.supplier_id)
        if current_supplier and current_supplier not in suppliers:
            suppliers.append(current_supplier)
        products = s.exec(select(Product).where(Product.is_active == True).order_by(Product.name)).all()
        existing_product_ids = {row.product_id for row in s.exec(
            select(StockEntryItem).where(StockEntryItem.stock_entry_id == entry.id)
        ).all()}
        for pid in existing_product_ids:
            product = s.get(Product, pid)
            if product and product not in products:
                products.append(product)
        categories = s.exec(select(Category).order_by(Category.name)).all()
        entry_items = s.exec(select(StockEntryItem).where(StockEntryItem.stock_entry_id == entry.id).order_by(StockEntryItem.id)).all()
    return render(request, "stock_entry_form.html", entry=entry, entry_items=entry_items,
                  suppliers=suppliers, products=products, categories=categories, is_edit=True,
                  received_at_input=_tehran_datetime_input(entry.received_at),
                  purchase_date_input=_tehran_datetime_input(entry.purchase_date) if entry.purchase_date else "",
                  can_create_product=user.has_permission("create_product"),
                  can_view_purchase_cost=True)

@router.post("/api/stock-entry/products/add")
async def add_product_from_stock_entry(request: Request,
                                       user: User = Depends(require_permission("create_stock_entry"))):
    if not user.has_permission("create_product"):
        raise HTTPException(403, "دسترسی افزودن محصول را ندارید")
    verify_csrf_header(request)
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "اطلاعات محصول نامعتبر است") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "ساختار اطلاعات محصول نامعتبر است")
    name = str(payload.get("name", "")).strip()[:180]
    if not name:
        raise HTTPException(400, "نام محصول الزامی است")
    price = _stock_entry_int(payload.get("price"), "قیمت فروش", optional=True)
    purchase_price = _stock_entry_int(payload.get("purchase_price"), "قیمت خرید", optional=True)
    threshold = _stock_entry_int(payload.get("low_stock_threshold", 0), "حد هشدار") or 0
    raw_categories = payload.get("category_ids") or []
    try:
        category_ids = sorted({int(value) for value in raw_categories})
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "دسته‌بندی انتخاب‌شده نامعتبر است") from exc
    with Session(engine) as s:
        if s.exec(select(Product).where(Product.name == name)).first():
            raise HTTPException(400, f"محصول «{name}» قبلاً وجود دارد؛ از فهرست انتخابش کنید")
        _validate_category_ids(s, category_ids)
        product = Product(name=name, price=price, purchase_price=purchase_price,
                          stock_quantity=0, low_stock_threshold=threshold,
                          is_active=True, created_by_id=user.id, updated_by_id=user.id)
        s.add(product)
        s.flush()
        _replace_product_categories(s, product.id, category_ids)
        s.commit()
        response_data = {"id": product.id, "name": product.name, "price": product.price,
                         "purchase_price": product.purchase_price, "stock_quantity": 0}
    write_audit(engine, request, "product.create_from_stock_entry", user=user,
                target_type="product", target_id=response_data["id"],
                metadata_json=json.dumps({"name": name}, ensure_ascii=False))
    return response_data

@router.post("/api/stock-entries/add")
async def add_stock_entry(request: Request, user: User = Depends(require_permission("create_stock_entry"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        header = _stock_entry_header(form, s)
        lines = _stock_entry_form_lines(form, s)
        entry = StockEntry(**header, created_by_id=user.id, updated_by_id=user.id)
        s.add(entry)
        s.flush()
        for line in lines:
            product = line["product"]
            old_sale, old_purchase = product.price, product.purchase_price
            product.price = line["unit_sale_price"]
            product.purchase_price = line["unit_purchase_price"]
            product.stock_quantity += line["quantity"]
            product.updated_at = utcnow()
            product.updated_by_id = user.id
            s.add(product)
            _record_stock_price_history(s, product, old_sale, old_purchase, user)
            s.add(StockEntryItem(
                stock_entry_id=entry.id, product_id=product.id, product_name=product.name,
                quantity=line["quantity"], unit_purchase_price=line["unit_purchase_price"],
                unit_sale_price=line["unit_sale_price"], previous_purchase_price=old_purchase,
                previous_sale_price=old_sale, purchase_price_applied=True, sale_price_applied=True,
            ))
            s.add(InventoryMovement(
                product_id=product.id, quantity_change=line["quantity"], reason="stock_entry",
                reference_type="stock_entry", reference_id=entry.id,
                note=f"ورود کالا از {entry.supplier_name}", created_by_id=user.id,
            ))
        _stock_entry_history(s, entry, "created", user)
        s.commit()
        entry_id = entry.id
    write_audit(engine, request, "stock_entry.create", user=user, target_type="stock_entry", target_id=entry_id,
                metadata_json=json.dumps({"supplier": header["supplier_name"], "items": len(lines)}, ensure_ascii=False))
    return RedirectResponse(f"/stock-entries/{entry_id}", status_code=303)

@router.post("/api/stock-entries/{entry_id}/update")
async def update_stock_entry(entry_id: int, request: Request,
                             user: User = Depends(require_permission("edit_stock_entry"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        entry = s.get(StockEntry, entry_id)
        if not entry or entry.is_deleted:
            raise HTTPException(404, "ورود کالا پیدا نشد یا حذف شده است")
        before = _stock_entry_snapshot(s, entry)
        header = _stock_entry_header(form, s, current_entry=entry)
        old_items = s.exec(select(StockEntryItem).where(StockEntryItem.stock_entry_id == entry.id)).all()
        allowed_inactive_product_ids = {item.product_id for item in old_items}
        lines = _stock_entry_form_lines(form, s, allowed_inactive_product_ids)
        old_by_product = {item.product_id: item for item in old_items}
        new_by_product = {line["product"].id: line for line in lines}

        for pid in set(old_by_product) | set(new_by_product):
            product = s.get(Product, pid)
            if not product:
                raise HTTPException(400, "یکی از محصولات این ورود کالا دیگر در سیستم وجود ندارد")
            old_item = old_by_product.get(pid)
            new_line = new_by_product.get(pid)
            old_qty = old_item.quantity if old_item else 0
            new_qty = new_line["quantity"] if new_line else 0
            stock_delta = new_qty - old_qty
            if stock_delta:
                product.stock_quantity += stock_delta
                product.updated_at = utcnow()
                product.updated_by_id = user.id
                s.add(product)
                s.add(InventoryMovement(
                    product_id=pid, quantity_change=stock_delta, reason="stock_entry_edit",
                    reference_type="stock_entry", reference_id=entry.id,
                    note="اصلاح تعداد کالای ورودشده", created_by_id=user.id,
                ))

            if old_item and not new_line:
                _rebase_next_stock_item_prices(
                    s, pid, entry,
                    old_item.unit_purchase_price, old_item.previous_purchase_price,
                    old_item.unit_sale_price, old_item.previous_sale_price,
                    purchase_enabled=old_item.purchase_price_applied,
                    sale_enabled=old_item.sale_price_applied,
                )
                if not _has_later_stock_entry(s, pid, entry):
                    _rollback_stock_item_prices(s, old_item, product, user)
                s.delete(old_item)
                continue

            if old_item and new_line:
                old_sale, old_purchase = product.price, product.purchase_price
                later_receipt = _has_later_stock_entry(s, pid, entry)
                if old_item.purchase_price_applied and old_item.unit_purchase_price != new_line["unit_purchase_price"]:
                    _rebase_next_stock_item_prices(
                        s, pid, entry, old_item.unit_purchase_price, new_line["unit_purchase_price"],
                        old_item.unit_sale_price, old_item.unit_sale_price,
                        purchase_enabled=True, sale_enabled=False,
                    )
                if old_item.sale_price_applied and old_item.unit_sale_price != new_line["unit_sale_price"]:
                    _rebase_next_stock_item_prices(
                        s, pid, entry, old_item.unit_purchase_price, old_item.unit_purchase_price,
                        old_item.unit_sale_price, new_line["unit_sale_price"],
                        purchase_enabled=False, sale_enabled=True,
                    )
                sale_owned = (not later_receipt and old_item.sale_price_applied
                              and product.price == old_item.unit_sale_price)
                purchase_owned = (not later_receipt and old_item.purchase_price_applied
                                  and product.purchase_price == old_item.unit_purchase_price)
                if sale_owned:
                    product.price = new_line["unit_sale_price"]
                if purchase_owned:
                    product.purchase_price = new_line["unit_purchase_price"]
                _record_stock_price_history(s, product, old_sale, old_purchase, user)
                old_item.product_name = product.name
                old_item.quantity = new_line["quantity"]
                old_item.unit_purchase_price = new_line["unit_purchase_price"]
                old_item.unit_sale_price = new_line["unit_sale_price"]
                old_item.purchase_price_applied = (old_item.purchase_price_applied if later_receipt else purchase_owned)
                old_item.sale_price_applied = (old_item.sale_price_applied if later_receipt else sale_owned)
                old_item.previous_purchase_price = old_item.previous_purchase_price if old_item.purchase_price_applied else product.purchase_price
                old_item.previous_sale_price = old_item.previous_sale_price if old_item.sale_price_applied else product.price
                s.add(old_item)
            elif new_line:
                # Editing an older receipt must not overwrite prices set by a later receipt
                later_receipt = _has_later_stock_entry(s, pid, entry)
                old_sale, old_purchase = product.price, product.purchase_price
                if not later_receipt:
                    product.price = new_line["unit_sale_price"]
                    product.purchase_price = new_line["unit_purchase_price"]
                _record_stock_price_history(s, product, old_sale, old_purchase, user)
                s.add(StockEntryItem(
                    stock_entry_id=entry.id, product_id=product.id, product_name=product.name,
                    quantity=new_line["quantity"], unit_purchase_price=new_line["unit_purchase_price"],
                    unit_sale_price=new_line["unit_sale_price"], previous_purchase_price=old_purchase,
                    previous_sale_price=old_sale, purchase_price_applied=not later_receipt,
                    sale_price_applied=not later_receipt,
                ))

        for key, value in header.items():
            setattr(entry, key, value)
        entry.updated_at = utcnow()
        entry.updated_by_id = user.id
        s.add(entry)
        after = _stock_entry_snapshot(s, entry)
        _stock_entry_history(s, entry, "updated", user, {"before": before, "after": after})
        s.commit()
    write_audit(engine, request, "stock_entry.update", user=user, target_type="stock_entry", target_id=entry_id)
    return RedirectResponse(f"/stock-entries/{entry_id}", status_code=303)

@router.post("/api/stock-entries/{entry_id}/delete")
async def delete_stock_entry(entry_id: int, request: Request,
                             user: User = Depends(require_permission("delete_stock_entry"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        entry = s.get(StockEntry, entry_id)
        if not entry or entry.is_deleted:
            raise HTTPException(404, "ورود کالا پیدا نشد یا قبلاً حذف شده است")
        before = _stock_entry_snapshot(s, entry)
        items = s.exec(select(StockEntryItem).where(StockEntryItem.stock_entry_id == entry.id)).all()
        for item in items:
            product = s.get(Product, item.product_id)
            if not product:
                continue
            product.stock_quantity -= item.quantity
            product.updated_at = utcnow()
            product.updated_by_id = user.id
            s.add(product)
            s.add(InventoryMovement(
                product_id=product.id, quantity_change=-item.quantity, reason="stock_entry_delete",
                reference_type="stock_entry", reference_id=entry.id,
                note="حذف ورود کالا از انبار", created_by_id=user.id,
            ))
            _rebase_next_stock_item_prices(
                s, product.id, entry,
                item.unit_purchase_price, item.previous_purchase_price,
                item.unit_sale_price, item.previous_sale_price,
                purchase_enabled=item.purchase_price_applied,
                sale_enabled=item.sale_price_applied,
            )
            if not _has_later_stock_entry(s, product.id, entry):
                _rollback_stock_item_prices(s, item, product, user)
        entry.is_deleted = True
        entry.updated_at = utcnow()
        entry.updated_by_id = user.id
        s.add(entry)
        _stock_entry_history(s, entry, "deleted", user, before)
        s.commit()
    write_audit(engine, request, "stock_entry.delete", user=user, target_type="stock_entry", target_id=entry_id)
    return RedirectResponse(f"/stock-entries/{entry_id}", status_code=303)

@router.post("/api/stock-entries/{entry_id}/restore")
async def restore_stock_entry(entry_id: int, request: Request,
                              user: User = Depends(require_permission("restore_stock_entry"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        entry = s.get(StockEntry, entry_id)
        if not entry or not entry.is_deleted:
            raise HTTPException(404, "ورود کالای حذف‌شده پیدا نشد")
        before = _stock_entry_snapshot(s, entry)
        items = s.exec(select(StockEntryItem).where(StockEntryItem.stock_entry_id == entry.id)).all()
        for item in items:
            product = s.get(Product, item.product_id)
            if not product:
                continue
            product.stock_quantity += item.quantity
            product.updated_at = utcnow()
            product.updated_by_id = user.id
            old_sale, old_purchase = product.price, product.purchase_price
            _rebase_next_stock_item_prices(
                s, product.id, entry,
                item.previous_purchase_price, item.unit_purchase_price,
                item.previous_sale_price, item.unit_sale_price,
                purchase_enabled=item.purchase_price_applied,
                sale_enabled=item.sale_price_applied,
            )
            later_receipt = _has_later_stock_entry(s, product.id, entry)
            if not later_receipt and item.sale_price_applied and product.price == item.previous_sale_price:
                product.price = item.unit_sale_price
            elif not later_receipt:
                item.sale_price_applied = False
            if not later_receipt and item.purchase_price_applied and product.purchase_price == item.previous_purchase_price:
                product.purchase_price = item.unit_purchase_price
            elif not later_receipt:
                item.purchase_price_applied = False
            _record_stock_price_history(s, product, old_sale, old_purchase, user)
            s.add(product)
            s.add(item)
            s.add(InventoryMovement(
                product_id=product.id, quantity_change=item.quantity, reason="stock_entry_restore",
                reference_type="stock_entry", reference_id=entry.id,
                note="بازیابی ورود کالای حذف‌شده", created_by_id=user.id,
            ))
        entry.is_deleted = False
        entry.updated_at = utcnow()
        entry.updated_by_id = user.id
        s.add(entry)
        after = _stock_entry_snapshot(s, entry)
        _stock_entry_history(s, entry, "restored", user, {"before": before, "after": after})
        s.commit()
    write_audit(engine, request, "stock_entry.restore", user=user, target_type="stock_entry", target_id=entry_id)
    return RedirectResponse(f"/stock-entries/{entry_id}", status_code=303)

@router.get("/stock-entries/{entry_id}", response_class=HTMLResponse)
def stock_entry_detail_page(entry_id: int, request: Request,
                            user: User = Depends(require_any_permission(
                                "view_stock_entries", "create_stock_entry", "edit_stock_entry",
                                "delete_stock_entry", "restore_stock_entry"))):
    with Session(engine) as s:
        entry = s.get(StockEntry, entry_id)
        if not entry:
            raise HTTPException(404, "ورود کالا پیدا نشد")
        can_manage_or_view_all = any(user.has_permission(key) for key in (
            "view_stock_entries", "edit_stock_entry", "delete_stock_entry", "restore_stock_entry"
        ))
        if not can_manage_or_view_all and entry.created_by_id != user.id:
            raise HTTPException(403, "برای مشاهده این ورود کالا دسترسی ندارید")
        items = s.exec(select(StockEntryItem).where(StockEntryItem.stock_entry_id == entry.id).order_by(StockEntryItem.id)).all()
        history = s.exec(select(StockEntryHistory).where(StockEntryHistory.stock_entry_id == entry.id)
                         .order_by(desc(StockEntryHistory.created_at), desc(StockEntryHistory.id))).all()
        actors = {}
        history_summaries = {}
        can_view_cost = (user.has_permission("view_purchase_cost")
                         or user.has_permission("create_stock_entry")
                         or user.has_permission("edit_stock_entry"))
        for event in history:
            actor = s.get(User, event.changed_by_id) if event.changed_by_id else None
            actors[event.id] = (actor.full_name or actor.username) if actor else "-"
            history_summaries[event.id] = _stock_entry_history_summary(event, can_view_cost)
    return render(request, "stock_entry_detail.html", entry=entry, items=items, history=history,
                  history_actors=actors, history_summaries=history_summaries,
                  total=sum(item.quantity * item.unit_purchase_price for item in items),
                  can_view_purchase_cost=can_view_cost,
                  can_edit_stock_entry=user.has_permission("edit_stock_entry"),
                  can_delete_stock_entry=user.has_permission("delete_stock_entry"),
                  can_restore_stock_entry=user.has_permission("restore_stock_entry"),
                  format_tehran=format_jalali_tehran)

@router.get("/low-stock", response_class=HTMLResponse)
def low_stock_page(request: Request, user: User = Depends(require_any_permission("view_low_stock", "manage_stock_alerts"))):
    with Session(engine) as s:
        settings = s.exec(select(StoreSettings)).first()
        near_pct = (settings.near_border_percent if settings else 10) or 10
        products = s.exec(
            select(Product).where(Product.is_active == True)
            .order_by(Product.name)
        ).all()
        auto_alerts = []
        ignored_products = []
        for p in products:
            thresh = p.low_stock_threshold or 0
            near_border_limit = int(thresh * (1 + near_pct / 100.0)) if thresh > 0 else 0
            is_relevant = p.stock_quantity <= max(thresh, near_border_limit)
            if not is_relevant:
                continue
            if p.low_stock_ignored:
                ignored_products.append(p)
            else:
                shortage = max(0, thresh - p.stock_quantity)
                auto_alerts.append({
                    "type": "auto",
                    "id": p.id,
                    "name": p.name,
                    "current": p.stock_quantity,
                    "threshold": thresh,
                    "shortage": shortage,
                    "product": p,
                })
        custom_alerts = s.exec(
            select(CustomStockAlert)
            .order_by(CustomStockAlert.is_ignored, CustomStockAlert.created_at.desc())
        ).all()
    return render(request, "low_stock.html",
                  auto_alerts=auto_alerts,
                  custom_alerts=custom_alerts,
                  ignored_products=ignored_products,
                  can_manage_stock_alerts=user.has_permission("manage_stock_alerts"))

@router.post("/api/product/{pid}/ignore-low-stock")
async def ignore_low_stock(pid: int, request: Request, user: User = Depends(require_permission("manage_stock_alerts"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404, "محصول پیدا نشد")
        p.low_stock_ignored = True
        p.updated_at = utcnow()
        p.updated_by_id = user.id
        s.add(p)
        s.commit()
    write_audit(engine, request, "product.ignore_low_stock", user=user, target_type="product", target_id=pid)
    return RedirectResponse("/low-stock", status_code=303)

@router.post("/api/product/{pid}/unignore-low-stock")
async def unignore_low_stock(pid: int, request: Request, user: User = Depends(require_permission("manage_stock_alerts"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404, "محصول پیدا نشد")
        p.low_stock_ignored = False
        p.updated_at = utcnow()
        p.updated_by_id = user.id
        s.add(p)
        s.commit()
    return RedirectResponse("/low-stock", status_code=303)

@router.post("/api/custom-alert/add")
async def add_custom_alert(request: Request, user: User = Depends(require_permission("manage_stock_alerts"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    name = str(form.get("name", "")).strip()
    desired = _parse_stock_value(form.get("desired_quantity", "1"), "تعداد مورد نیاز")
    note = str(form.get("note", "")).strip() or None
    if not name:
        raise HTTPException(400, "نام الزامی است")
    if desired < 1:
        desired = 1
    with Session(engine) as s:
        alert = CustomStockAlert(
            name=name,
            desired_quantity=desired,
            note=note,
            created_by_id=user.id,
        )
        s.add(alert)
        s.commit()
        aid = alert.id
    write_audit(engine, request, "custom_alert.create", user=user, target_type="custom_alert", target_id=aid,
                metadata_json=json.dumps({"name": name, "desired": desired}, ensure_ascii=False))
    return RedirectResponse("/low-stock", status_code=303)

@router.post("/api/custom-alert/{aid}/delete")
async def delete_custom_alert(aid: int, request: Request, user: User = Depends(require_permission("manage_stock_alerts"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        alert = s.get(CustomStockAlert, aid)
        if not alert:
            raise HTTPException(404, "هشدار پیدا نشد")
        s.delete(alert)
        s.commit()
    write_audit(engine, request, "custom_alert.delete", user=user, target_type="custom_alert", target_id=aid)
    return RedirectResponse("/low-stock", status_code=303)

@router.post("/api/custom-alert/{aid}/unignore")
async def unignore_custom_alert(aid: int, request: Request, user: User = Depends(require_permission("manage_stock_alerts"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        alert = s.get(CustomStockAlert, aid)
        if not alert:
            raise HTTPException(404, "هشدار پیدا نشد")
        alert.is_ignored = False
        alert.updated_at = utcnow()
        s.add(alert)
        s.commit()
    return RedirectResponse("/low-stock", status_code=303)

@router.post("/api/custom-alert/{aid}/ignore")
async def ignore_custom_alert(aid: int, request: Request, user: User = Depends(require_permission("manage_stock_alerts"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        alert = s.get(CustomStockAlert, aid)
        if not alert:
            raise HTTPException(404, "هشدار پیدا نشد")
        alert.is_ignored = True
        alert.updated_at = utcnow()
        s.add(alert)
        s.commit()
    return RedirectResponse("/low-stock", status_code=303)

