"""HTTP routes for the catalog domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    BulkPriceUpdateItem,
    BulkPriceUpdateOperation,
    Category,
    Column,
    Depends,
    HTMLResponse,
    HTTPException,
    InventoryMovement,
    Product,
    ProductCategoryLink,
    ProductPriceHistory,
    RedirectResponse,
    Request,
    SaleItemValue,
    SaleValue,
    Session,
    StoreSettings,
    User,
    _bulk_collect_rows,
    _bulk_normalize_filter,
    _bulk_parse_adjustment,
    _bulk_preview_signature,
    _get_columns,
    _parse_optional_amount,
    _parse_stock_value,
    _persian_product_sort_key,
    _read_bulk_json,
    _read_category_ids,
    _replace_product_categories,
    _validate_category_ids,
    desc,
    engine,
    hmac,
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

@router.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, user: User = Depends(require_any_permission(
    "view_products", "create_product", "edit_product", "delete_product",
    "view_current_columns", "add_column", "delete_column",
    "view_product_history", "view_stock_history", "manage_return_settings",
))):
    can_access_products = any(user.has_permission(key) for key in (
        "view_products", "create_product", "edit_product", "delete_product",
        "view_product_history", "view_stock_history"
    ))
    can_access_columns = any(user.has_permission(key) for key in (
        "view_current_columns", "add_column", "delete_column"
    ))
    with Session(engine) as s:
        columns = _get_columns(s) if can_access_columns else []
        products = s.exec(select(Product).order_by(Product.name)).all() if can_access_products else []
        categories = s.exec(select(Category)).all() if can_access_products else []
        categories.sort(key=lambda category: _persian_product_sort_key(category.name))
        product_ids = [p.id for p in products]
        product_category_ids: dict[int, list[int]] = {pid: [] for pid in product_ids}
        if product_ids:
            links = s.exec(
                select(ProductCategoryLink).where(ProductCategoryLink.product_id.in_(product_ids))
            ).all()
            for link in links:
                product_category_ids.setdefault(link.product_id, []).append(link.category_id)
        store_settings = s.exec(select(StoreSettings)).first()
        return_deduction_percent = store_settings.return_deduction_percent if store_settings else 15
        near_border_percent = store_settings.near_border_percent if store_settings else 10
        product_creators = {}
        for p in products:
            if p.created_by_id:
                creator = s.get(User, p.created_by_id)
                if creator:
                    product_creators[p.id] = creator.username
        category_options = [{"id": c.id, "name": c.name} for c in categories]
        category_names = {c.id: c.name for c in categories}
        product_category_names = {
            pid: [category_names[cid] for cid in ids if cid in category_names]
            for pid, ids in product_category_ids.items()
        }
    return render(
        request, "admin.html", columns=columns, products=products,
        categories=category_options, product_category_ids=product_category_ids,
        product_category_names=product_category_names, product_creators=product_creators,
        return_deduction_percent=return_deduction_percent,
        near_border_percent=near_border_percent,
        can_view_purchase_cost=user.has_permission("view_purchase_cost"),
        can_view_products=user.has_permission("view_products"),
        can_create_product=user.has_permission("create_product"),
        can_edit_product=user.has_permission("edit_product"),
        can_delete_product=user.has_permission("delete_product"),
        can_view_columns=user.has_permission("view_current_columns"),
        can_add_column=user.has_permission("add_column"),
        can_delete_column=user.has_permission("delete_column"),
        can_manage_return_settings=user.has_permission("manage_return_settings"),
        can_view_product_history=user.has_permission("view_product_history"),
        can_view_stock_history=user.has_permission("view_stock_history"),
    )

@router.get("/admin/bulk-price-update", response_class=HTMLResponse)
def bulk_price_update_page(request: Request,
                           user: User = Depends(require_permission("bulk_price_update"))):
    with Session(engine) as s:
        categories = s.exec(select(Category)).all()
        categories.sort(key=lambda category: _persian_product_sort_key(category.name))
        operations = s.exec(
            select(BulkPriceUpdateOperation).order_by(desc(BulkPriceUpdateOperation.id)).limit(30)
        ).all()
        operation_users = {}
        for operation in operations:
            if operation.created_by_id:
                creator = s.get(User, operation.created_by_id)
                operation_users[operation.id] = creator.username if creator else "کاربر حذف‌شده"
    return render(
        request,
        "bulk_price_update.html",
        categories=[{"id": c.id, "name": c.name} for c in categories],
        operations=operations,
        operation_users=operation_users,
        can_view_purchase_cost=user.has_permission("view_purchase_cost"),
    )

@router.post("/api/bulk-price/preview")
async def bulk_price_update_preview(
    request: Request,
    user: User = Depends(require_permission("bulk_price_update")),
):
    verify_csrf_header(request)
    payload = await _read_bulk_json(request)
    with Session(engine) as s:
        normalized_filter = _bulk_normalize_filter(payload.get("filters"), s, user)
        adjustment = _bulk_parse_adjustment(payload, user)
        rows = _bulk_collect_rows(s, normalized_filter, adjustment)

    if not rows:
        return {
            "matched_count": 0,
            "shown_count": 0,
            "products": [],
            "total_before": 0,
            "total_after": 0,
            "total_delta": 0,
            "preview_token": _bulk_preview_signature(request, normalized_filter, adjustment, rows),
        }

    preview_token = _bulk_preview_signature(request, normalized_filter, adjustment, rows)
    shown_rows = rows[:150]
    return {
        "matched_count": len(rows),
        "shown_count": len(shown_rows),
        "products": shown_rows,
        "total_before": sum(row["old_value"] for row in rows),
        "total_after": sum(row["new_value"] for row in rows),
        "total_delta": sum(row["new_value"] - row["old_value"] for row in rows),
        "preview_token": preview_token,
    }

@router.post("/api/bulk-price/apply")
async def bulk_price_update_apply(
    request: Request,
    user: User = Depends(require_permission("bulk_price_update")),
):
    verify_csrf_header(request)
    payload = await _read_bulk_json(request)
    preview_token = str(payload.get("preview_token", ""))
    if not preview_token:
        raise HTTPException(400, "ابتدا پیش‌نمایش را دریافت کنید")

    with Session(engine) as s:
        normalized_filter = _bulk_normalize_filter(payload.get("filters"), s, user)
        adjustment = _bulk_parse_adjustment(payload, user)
        rows = _bulk_collect_rows(s, normalized_filter, adjustment)
        expected_token = _bulk_preview_signature(request, normalized_filter, adjustment, rows)
        if not hmac.compare_digest(preview_token, expected_token):
            raise HTTPException(
                409,
                "اطلاعات محصولات از زمان پیش‌نمایش تغییر کرده است؛ برای جلوگیری از اعمال قیمت اشتباه، دوباره پیش‌نمایش بگیرید.",
            )
        if not rows:
            raise HTTPException(400, "هیچ محصولی برای تغییر قیمت پیدا نشد")

        now = utcnow()
        operation = BulkPriceUpdateOperation(
            target_field=adjustment["target_field"],
            change_type=adjustment["change_type"],
            direction=adjustment["direction"],
            change_value=adjustment["value"],
            filter_json=json.dumps(normalized_filter, ensure_ascii=False, sort_keys=True),
            matched_count=len(rows),
            created_by_id=user.id,
            created_at=now,
            applied_at=now,
            status="applied",
        )
        s.add(operation)
        s.flush()
        operation_id = operation.id
        target_field = adjustment["target_field"]

        for row in rows:
            product = s.get(Product, row["product_id"])
            if not product or getattr(product, target_field) != row["old_value"]:
                raise HTTPException(409, "یکی از محصولات هم‌زمان تغییر کرده است؛ پیش‌نمایش را دوباره بگیرید")

            old_price = product.price
            old_purchase_price = product.purchase_price
            setattr(product, target_field, row["new_value"])
            product.updated_at = now
            product.updated_by_id = user.id
            s.add(product)

            history = ProductPriceHistory(
                product_id=product.id,
                old_price=old_price,
                new_price=product.price,
                old_purchase_price=old_purchase_price,
                new_purchase_price=product.purchase_price,
                changed_by_id=user.id,
                changed_at=now,
            )
            s.add(history)
            s.flush()
            s.add(BulkPriceUpdateItem(
                operation_id=operation_id,
                product_id=product.id,
                old_value=row["old_value"],
                new_value=row["new_value"],
                price_history_id=history.id,
                rolled_back=False,
            ))

        s.commit()

    write_audit(
        engine, request, "product.bulk_price_update", user=user,
        target_type="bulk_price_update", target_id=operation_id,
        metadata_json=json.dumps({
            "target_field": adjustment["target_field"],
            "change_type": adjustment["change_type"],
            "direction": adjustment["direction"],
            "value": adjustment["value"],
            "matched_count": len(rows),
            "filter": normalized_filter,
        }, ensure_ascii=False),
    )
    return {"ok": True, "operation_id": operation_id, "updated_count": len(rows)}

@router.post("/api/bulk-price/operations/{operation_id}/rollback")
async def bulk_price_update_rollback(
    operation_id: int,
    request: Request,
    user: User = Depends(require_permission("bulk_price_update")),
):
    verify_csrf_header(request)
    rolled_back_count = 0
    skipped_count = 0
    with Session(engine) as s:
        operation = s.get(BulkPriceUpdateOperation, operation_id)
        if not operation:
            raise HTTPException(404, "عملیات گروهی پیدا نشد")
        target_field = operation.target_field
        if target_field == "purchase_price" and not user.has_permission("view_purchase_cost"):
            raise HTTPException(403, "برای بازگردانی تغییر قیمت خرید دسترسی لازم را ندارید")
        items = s.exec(
            select(BulkPriceUpdateItem).where(
                BulkPriceUpdateItem.operation_id == operation_id
            ).order_by(BulkPriceUpdateItem.id)
        ).all()
        if not items:
            raise HTTPException(400, "برای این عملیات سابقه‌ای وجود ندارد")

        now = utcnow()
        for item in items:
            if item.rolled_back:
                continue
            if not item.price_history_id:
                skipped_count += 1
                continue
            product = s.get(Product, item.product_id)
            original_history = s.get(ProductPriceHistory, item.price_history_id)
            if not product or not original_history or getattr(product, target_field) != item.new_value:
                skipped_count += 1
                continue

            if target_field == "price":
                field_changed_afterward = s.exec(
                    select(ProductPriceHistory.id).where(
                        ProductPriceHistory.product_id == item.product_id,
                        ProductPriceHistory.id > original_history.id,
                        ProductPriceHistory.old_price.is_distinct_from(ProductPriceHistory.new_price),
                    ).limit(1)
                ).first()
            else:
                field_changed_afterward = s.exec(
                    select(ProductPriceHistory.id).where(
                        ProductPriceHistory.product_id == item.product_id,
                        ProductPriceHistory.id > original_history.id,
                        ProductPriceHistory.old_purchase_price.is_distinct_from(
                            ProductPriceHistory.new_purchase_price
                        ),
                    ).limit(1)
                ).first()
            if field_changed_afterward:
                skipped_count += 1
                continue

            old_price = product.price
            old_purchase_price = product.purchase_price
            setattr(product, target_field, item.old_value)
            product.updated_at = now
            product.updated_by_id = user.id
            s.add(product)

            rollback_history = ProductPriceHistory(
                product_id=product.id,
                old_price=old_price,
                new_price=product.price,
                old_purchase_price=old_purchase_price,
                new_purchase_price=product.purchase_price,
                changed_by_id=user.id,
                changed_at=now,
            )
            s.add(rollback_history)
            s.flush()
            item.rolled_back = True
            item.rollback_history_id = rollback_history.id
            s.add(item)
            rolled_back_count += 1

        # Count all stored rollback flags, including items reverted in earlier partial attempts.
        operation.rolled_back_count = sum(1 for item in items if item.rolled_back)
        if operation.rolled_back_count == len(items):
            operation.status = "rolled_back"
        elif operation.rolled_back_count:
            operation.status = "partially_rolled_back"
        else:
            operation.status = "applied"
        if rolled_back_count:
            operation.rolled_back_at = now
        s.add(operation)
        s.commit()
        status = operation.status

    write_audit(
        engine, request, "product.bulk_price_update.rollback", user=user,
        target_type="bulk_price_update", target_id=operation_id,
        metadata_json=json.dumps({
            "rolled_back_count": rolled_back_count,
            "skipped_count": skipped_count,
            "status": status,
        }, ensure_ascii=False),
    )
    return {
        "ok": True,
        "operation_id": operation_id,
        "rolled_back_count": rolled_back_count,
        "skipped_count": skipped_count,
        "status": status,
    }

@router.post("/api/column/add")
async def add_column(request: Request, user: User = Depends(require_permission("add_column"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    name = str(form.get("name", "")).strip() or "ستون جدید"
    scope = str(form.get("scope", "sale"))
    if scope not in ("sale", "item"):
        scope = "sale"
    with Session(engine) as s:
        if s.exec(select(Column).where(Column.name == name)).first():
            raise HTTPException(400, f"ستون با نام «{name}» وجود دارد")
        col = Column(
            name=name,
            type=str(form.get("type", "text")),
            options=str(form.get("options")) or None,
            required=form.get("required") == "on",
            is_default=form.get("is_default") == "on",
            order=len(s.exec(select(Column)).all()),
            scope=scope,
        )
        s.add(col)
        s.commit()
        cid = col.id
    write_audit(engine, request, "column.create", user=user, target_type="column", target_id=cid,
                metadata_json=json.dumps({"name": name, "scope": scope}, ensure_ascii=False))
    return RedirectResponse("/admin", status_code=303)

@router.post("/api/column/delete")
async def delete_column(request: Request, user: User = Depends(require_permission("delete_column"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    try:
        cid = int(str(form.get("id")))
    except (ValueError, TypeError):
        raise HTTPException(400, "شناسه ستون نامعتبر است")
    with Session(engine) as s:
        col = s.get(Column, cid)
        if col:
            for v in s.exec(select(SaleValue).where(SaleValue.column_id == cid)).all():
                s.delete(v)
            for v in s.exec(select(SaleItemValue).where(SaleItemValue.column_id == cid)).all():
                s.delete(v)
            s.delete(col)
            s.commit()
    write_audit(engine, request, "column.delete", user=user, target_type="column", target_id=cid)
    return RedirectResponse("/admin", status_code=303)

@router.post("/api/product/add")
async def add_product(request: Request, user: User = Depends(require_permission("create_product"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    name = str(form.get("name", "")).strip()
    price = _parse_optional_amount(form.get("price"), "قیمت فروش")
    purchase_price = (_parse_optional_amount(form.get("purchase_price"), "قیمت خرید")
                      if user.has_permission("view_purchase_cost") else None)
    initial_stock = _parse_stock_value(form.get("stock_quantity", "0"), "موجودی اولیه")
    low_stock_threshold = _parse_stock_value(form.get("low_stock_threshold", "0"), "حد هشدار موجودی")
    category_ids = _read_category_ids(form)
    if initial_stock < 0:
        raise HTTPException(400, "موجودی اولیه نمی‌تواند منفی باشد")
    if not name:
        raise HTTPException(400, "نام محصول الزامی است")

    with Session(engine) as s:
        _validate_category_ids(s, category_ids)
        if s.exec(select(Product).where(Product.name == name)).first():
            raise HTTPException(400, f"محصول «{name}» قبلاً وجود دارد")
        p = Product(name=name, price=price, purchase_price=purchase_price,
                    stock_quantity=initial_stock, low_stock_threshold=low_stock_threshold,
                    is_active=True,
                    created_by_id=user.id, updated_by_id=user.id)
        s.add(p)
        s.flush()
        pid = p.id
        _replace_product_categories(s, pid, category_ids)
        if initial_stock:
            s.add(InventoryMovement(
                product_id=pid, quantity_change=initial_stock,
                reason="initial_stock", note="موجودی اولیه هنگام ساخت محصول",
                created_by_id=user.id,
            ))
        s.commit()

    write_audit(engine, request, "product.create", user=user, target_type="product", target_id=pid,
                metadata_json=json.dumps({"name": name, "price": price,
                                          "initial_stock": initial_stock,
                                          "category_ids": category_ids}, ensure_ascii=False))
    return RedirectResponse("/admin", status_code=303)

@router.post("/api/product/{pid}/update")
async def update_product(pid: int, request: Request, user: User = Depends(require_permission("edit_product"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    new_name = str(form.get("name", "")).strip()
    new_price = _parse_optional_amount(form.get("price"), "قیمت فروش")
    new_purchase_price = (_parse_optional_amount(form.get("purchase_price"), "قیمت خرید")
                         if user.has_permission("view_purchase_cost") else None)
    new_stock = _parse_stock_value(form.get("stock_quantity", "0"))
    new_threshold = _parse_stock_value(form.get("low_stock_threshold", "0"), "حد هشدار موجودی")
    category_ids = _read_category_ids(form)
    if not new_name:
        raise HTTPException(400, "نام محصول الزامی است")

    with Session(engine) as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404, "محصول پیدا نشد")
        _validate_category_ids(s, category_ids)
        dup = s.exec(select(Product).where(Product.name == new_name, Product.id != pid)).first()
        if dup:
            raise HTTPException(400, f"محصول دیگری با نام «{new_name}» وجود دارد")

        old_price = p.price
        old_purchase_price = p.purchase_price
        old_stock = p.stock_quantity
        price_changed = old_price != new_price
        purchase_changed = (user.has_permission("view_purchase_cost")
                            and old_purchase_price != new_purchase_price)
        stock_delta = new_stock - old_stock

        p.name = new_name
        p.price = new_price
        if user.has_permission("view_purchase_cost"):
            p.purchase_price = new_purchase_price
        p.stock_quantity = new_stock
        p.low_stock_threshold = new_threshold
        p.updated_at = utcnow()
        p.updated_by_id = user.id
        s.add(p)
        _replace_product_categories(s, pid, category_ids)

        if price_changed or purchase_changed:
            s.add(ProductPriceHistory(
                product_id=pid,
                old_price=old_price,
                new_price=new_price,
                old_purchase_price=old_purchase_price,
                new_purchase_price=p.purchase_price,
                changed_by_id=user.id,
            ))
        if stock_delta:
            s.add(InventoryMovement(
                product_id=pid, quantity_change=stock_delta,
                reason="manual_adjustment", note="اصلاح دستی موجودی از صفحه مدیریت محصولات",
                created_by_id=user.id,
            ))
        s.commit()

    write_audit(engine, request, "product.update", user=user, target_type="product", target_id=pid,
                metadata_json=json.dumps({"stock_delta": stock_delta,
                                          "purchase_price_changed": purchase_changed,
                                          "category_ids": category_ids}, ensure_ascii=False))
    return RedirectResponse("/admin", status_code=303)

@router.post("/api/product/delete")
async def delete_product(request: Request, user: User = Depends(require_permission("delete_product"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    try:
        pid = int(str(form.get("id")))
    except (ValueError, TypeError):
        raise HTTPException(400, "شناسه محصول نامعتبر است")
    with Session(engine) as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404, "محصول پیدا نشد")
        # Historical invoice references must remain valid: archive instead of hard-delete
        p.is_active = False
        p.updated_at = utcnow()
        p.updated_by_id = user.id
        s.add(p)
        s.commit()
    write_audit(engine, request, "product.archive", user=user, target_type="product", target_id=pid)
    return RedirectResponse("/admin", status_code=303)

@router.post("/api/product/{pid}/activate")
async def activate_product(pid: int, request: Request, user: User = Depends(require_permission("edit_product"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        product = s.get(Product, pid)
        if not product:
            raise HTTPException(404, "محصول پیدا نشد")
        product.is_active = True
        product.updated_at = utcnow()
        product.updated_by_id = user.id
        s.add(product)
        s.commit()
    write_audit(engine, request, "product.activate", user=user, target_type="product", target_id=pid)
    return RedirectResponse("/admin", status_code=303)

@router.get("/api/product/{pid}/history")
def product_history(pid: int, user: User = Depends(require_permission("view_product_history"))):
    can_view_cost = user.has_permission("view_purchase_cost")
    with Session(engine) as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404, "محصول پیدا نشد")
        rows = s.exec(
            select(ProductPriceHistory)
            .where(ProductPriceHistory.product_id == pid)
            .order_by(desc(ProductPriceHistory.changed_at))
        ).all()
        result = []
        for r in rows:
            changer = s.get(User, r.changed_by_id) if r.changed_by_id else None
            item = {
                "old_price": r.old_price,
                "new_price": r.new_price,
                "changed_by": changer.username if changer else "?",
                "changed_at": r.changed_at.isoformat(),
            }
            if can_view_cost:
                item["old_purchase_price"] = r.old_purchase_price
                item["new_purchase_price"] = r.new_purchase_price
            result.append(item)
        return result

@router.get("/api/product/{pid}/stock-history")
def product_stock_history(pid: int, user: User = Depends(require_permission("view_stock_history"))):
    with Session(engine) as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404, "محصول پیدا نشد")
        rows = s.exec(select(InventoryMovement)
                      .where(InventoryMovement.product_id == pid)
                      .order_by(desc(InventoryMovement.created_at))
                      .limit(100)).all()
        result = []
        for row in rows:
            actor = s.get(User, row.created_by_id) if row.created_by_id else None
            result.append({
                "quantity_change": row.quantity_change,
                "reason": row.reason,
                "note": row.note,
                "created_by": actor.username if actor else "سیستم",
                "created_at": row.created_at.isoformat(),
            })
        return result

