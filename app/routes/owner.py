"""HTTP routes for the owner domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    AuditLog,
    Category,
    DeletedSale,
    Depends,
    HTMLResponse,
    HTTPException,
    IntegrityError,
    InventoryMovement,
    PERMISSION_KEYS,
    PERMISSION_LABELS,
    Product,
    ProductCategoryLink,
    RedirectResponse,
    Request,
    Sale,
    SaleItem,
    SaleItemValue,
    SaleValue,
    Session,
    StoreSettings,
    User,
    UserSession,
    WalletTransaction,
    _deactivate_descendant_tree,
    _escape_like,
    _managed_user_or_404,
    _normalize_product_search,
    _permission_groups_for_manager,
    _persian_product_sort_key,
    _prune_descendant_permissions,
    _submitted_permissions,
    _sync_legacy_permission_columns,
    _to_int,
    audit_action_label,
    audit_target_label,
    datetime,
    desc,
    engine,
    func,
    hash_password,
    json,
    render,
    require_any_permission,
    require_permission,
    sa_update,
    select,
    utcnow,
    verify_csrf,
    write_audit,
)

router = APIRouter()

@router.post("/api/owner/near-border-settings/update")
async def update_near_border_settings(request: Request, user: User = Depends(require_permission("manage_return_settings"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    raw = _to_int(form.get("near_border_percent"))
    if raw is None or raw < 0 or raw > 100:
        raise HTTPException(400, "درصد نامعتبر است")
    with Session(engine) as s:
        settings = s.exec(select(StoreSettings)).first()
        if not settings:
            settings = StoreSettings()
            s.add(settings)
        settings.near_border_percent = raw
        settings.updated_at = utcnow()
        s.add(settings)
        s.commit()
    write_audit(engine, request, "settings.near_border.update", user=user,
                metadata_json=json.dumps({"near_border_percent": raw}))
    return RedirectResponse("/admin", status_code=303)

@router.post("/api/owner/return-settings/update")
async def owner_return_settings_update(request: Request, user: User = Depends(require_permission("manage_return_settings"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    raw_percent = _to_int(form.get("return_deduction_percent"))
    if raw_percent is None or raw_percent < 0 or raw_percent > 100:
        raise HTTPException(400, "درصد کسر باید عددی بین ۰ تا ۱۰۰ باشد")
    with Session(engine) as s:
        settings = s.exec(select(StoreSettings)).first()
        if not settings:
            settings = StoreSettings(name="ShopCRM")
        settings.return_deduction_percent = raw_percent
        settings.updated_at = utcnow()
        s.add(settings)
        s.commit()
    write_audit(engine, request, "settings.return_deduction.update", user=user,
                metadata_json=json.dumps({"return_deduction_percent": raw_percent}))
    return RedirectResponse("/admin", status_code=303)

@router.get("/owner", response_class=HTMLResponse)
def owner_dashboard(request: Request, user: User = Depends(require_permission("view_owner_dashboard"))):
    with Session(engine) as s:
        users_count = s.exec(select(func.count(User.id)).where(User.is_deleted == False)).one()  # type: ignore
        audit_count = s.exec(select(func.count(AuditLog.id))).one()
        deleted_count = s.exec(select(func.count(DeletedSale.id))).one()
    return render(request, "owner/dashboard.html",
                  users_count=users_count, audit_count=audit_count, deleted_count=deleted_count)

@router.get("/owner/categories", response_class=HTMLResponse)
def owner_categories(request: Request, user: User = Depends(require_permission("manage_categories"))):
    with Session(engine) as s:
        categories = s.exec(select(Category)).all()
        categories.sort(key=lambda category: _persian_product_sort_key(category.name))
        counts = {}
        for category in categories:
            counts[category.id] = s.exec(
                select(func.count(ProductCategoryLink.id)).where(
                    ProductCategoryLink.category_id == category.id
                )
            ).one()
    return render(request, "owner/categories.html", categories=categories,
                  category_product_counts=counts,
                  page_error=request.query_params.get("error", ""))

@router.post("/api/owner/categories/add")
async def owner_category_add(request: Request, user: User = Depends(require_permission("manage_categories"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    name = str(form.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "نام دسته‌بندی الزامی است")
    if len(name) > 100:
        raise HTTPException(400, "نام دسته‌بندی نباید بیشتر از ۱۰۰ نویسه باشد")
    with Session(engine) as s:
        existing_names = s.exec(select(Category.name)).all()
        if any(_normalize_product_search(existing) == _normalize_product_search(name)
               for existing in existing_names):
            raise HTTPException(400, f"دسته‌بندی «{name}» از قبل وجود دارد")
        category = Category(name=name, created_by_id=user.id, updated_by_id=user.id)
        s.add(category)
        s.commit()
        category_id = category.id
    write_audit(engine, request, "category.create", user=user,
                target_type="category", target_id=category_id,
                metadata_json=json.dumps({"name": name}, ensure_ascii=False))
    return RedirectResponse("/owner/categories", status_code=303)

@router.post("/api/owner/categories/{category_id}/update")
async def owner_category_update(category_id: int, request: Request,
                                user: User = Depends(require_permission("manage_categories"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    name = str(form.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "نام دسته‌بندی الزامی است")
    if len(name) > 100:
        raise HTTPException(400, "نام دسته‌بندی نباید بیشتر از ۱۰۰ نویسه باشد")
    with Session(engine) as s:
        category = s.get(Category, category_id)
        if not category:
            raise HTTPException(404, "دسته‌بندی پیدا نشد")
        other_names = s.exec(select(Category).where(Category.id != category_id)).all()
        if any(_normalize_product_search(other.name) == _normalize_product_search(name)
               for other in other_names):
            raise HTTPException(400, f"دسته‌بندی «{name}» از قبل وجود دارد")
        old_name = category.name
        category.name = name
        category.updated_at = utcnow()
        category.updated_by_id = user.id
        s.add(category)
        s.commit()
    write_audit(engine, request, "category.update", user=user,
                target_type="category", target_id=category_id,
                metadata_json=json.dumps({"old_name": old_name, "new_name": name}, ensure_ascii=False))
    return RedirectResponse("/owner/categories", status_code=303)

@router.post("/api/owner/categories/{category_id}/delete")
async def owner_category_delete(category_id: int, request: Request,
                                user: User = Depends(require_permission("manage_categories"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    confirmed = str(form.get("confirm_unassign", "")) == "1"
    with Session(engine) as s:
        category = s.get(Category, category_id)
        if not category:
            raise HTTPException(404, "دسته‌بندی پیدا نشد")
        links = s.exec(
            select(ProductCategoryLink).where(ProductCategoryLink.category_id == category_id)
        ).all()
        if links and not confirmed:
            return RedirectResponse("/owner/categories?error=confirmation_required", status_code=303)
        category_name = category.name
        affected_product_count = len({link.product_id for link in links})
        for link in links:
            s.delete(link)
        s.delete(category)
        s.commit()
    write_audit(engine, request, "category.delete", user=user,
                target_type="category", target_id=category_id,
                metadata_json=json.dumps({"name": category_name,
                                          "unassigned_product_count": affected_product_count}, ensure_ascii=False))
    return RedirectResponse("/owner/categories", status_code=303)

@router.get("/owner/users", response_class=HTMLResponse)
def owner_users(request: Request, user: User = Depends(require_permission("manage_admins"))):
    with Session(engine) as s:
        stmt = select(User).where(User.is_deleted == False)
        if not user.is_owner():
            stmt = stmt.where(User.parent_user_id == user.id)
        users = s.exec(stmt.order_by(desc(User.created_at))).all()
        parent_ids = {account.parent_user_id for account in users if account.parent_user_id}
        parent_users = (
            s.exec(select(User).where(User.id.in_(parent_ids))).all()
            if parent_ids else []
        )
    parent_by_id = {parent.id: parent for parent in parent_users}
    parent_labels = {}
    for account in users:
        if account.role == "owner":
            parent_labels[account.id] = "حساب اصلی (مالک)"
        elif account.parent_user_id:
            parent = parent_by_id.get(account.parent_user_id)
            if parent:
                display_name = parent.full_name or parent.username
                parent_labels[account.id] = f"{display_name} (@{parent.username})"
            else:
                parent_labels[account.id] = f"زیرمجموعه حذف‌شده (شناسه {account.parent_user_id})"
        else:
            parent_labels[account.id] = "بدون زیرمجموعه مشخص"

    permission_summaries = {
        account.id: [label for key, label in ((k, PERMISSION_LABELS.get(k, k)) for k in PERMISSION_KEYS)
                     if account.has_permission(key)]
        for account in users
    }
    return render(request, "owner/users.html", users=users,
                  permission_summaries=permission_summaries,
                  parent_labels=parent_labels)

@router.get("/owner/users/new", response_class=HTMLResponse)
def owner_user_new(request: Request, user: User = Depends(require_permission("manage_admins"))):
    permission_groups = _permission_groups_for_manager(user)
    return render(request, "owner/user_form.html", mode="new", u=None,
                  permission_groups=permission_groups, selected_permissions=set(),
                  form_values={}, form_error="")

@router.post("/api/owner/users/add")
async def owner_user_add(request: Request, user: User = Depends(require_permission("manage_admins"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    full_name = str(form.get("full_name", "")).strip()
    permissions = _submitted_permissions(form, user)
    selected_permissions = {key for key, enabled in permissions.items() if enabled}
    permission_groups = _permission_groups_for_manager(user)
    form_values = {"username": username, "full_name": full_name}

    def show_form_error(message: str):
        # Re-render the form instead of exposing a raw JSON/API error page
        # Passwords are intentionally never sent back to the browser
        return render(
            request, "owner/user_form.html", mode="new", u=None,
            permission_groups=permission_groups,
            selected_permissions=selected_permissions,
            form_values=form_values, form_error=message,
        )

    if not username or not password:
        return show_form_error("لطفاً نام کاربری و رمز عبور را وارد کنید.")
    if len(password) < 4:
        return show_form_error("رمز عبور باید حداقل ۴ کاراکتر باشد.")

    with Session(engine) as s:
        if s.exec(select(User).where(User.username == username)).first():
            return show_form_error("این نام کاربری قبلاً ثبت شده است. لطفاً نام کاربری دیگری انتخاب کنید.")
        new_user = User(
            username=username,
            password_hash=hash_password(password),
            full_name=full_name or None,
            role="admin",
            parent_user_id=user.id,
            is_active=True,
            permissions_json=json.dumps(permissions, ensure_ascii=False, sort_keys=True),
        )
        _sync_legacy_permission_columns(new_user, permissions)
        s.add(new_user)
        try:
            s.commit()
        except IntegrityError:
            s.rollback()
            return show_form_error("این نام کاربری قبلاً ثبت شده است. لطفاً نام کاربری دیگری انتخاب کنید.")
        new_id = new_user.id

    write_audit(engine, request, "user.create", user=user, target_type="user", target_id=new_id,
                metadata_json=json.dumps({"username": username, "parent_user_id": user.id}, ensure_ascii=False))
    return RedirectResponse("/owner/users", status_code=303)

@router.get("/owner/users/{user_id}/edit", response_class=HTMLResponse)
def owner_user_edit(user_id: int, request: Request, user: User = Depends(require_permission("manage_admins"))):
    with Session(engine) as s:
        target = _managed_user_or_404(s, user, user_id)
        selected = {key for key in PERMISSION_KEYS if target.has_permission(key)}
        permission_groups = _permission_groups_for_manager(user)
    return render(request, "owner/user_form.html", mode="edit", u=target,
                  permission_groups=permission_groups, selected_permissions=selected,
                  form_values={}, form_error="")

@router.post("/api/owner/users/{user_id}/update")
async def owner_user_update(user_id: int, request: Request, user: User = Depends(require_permission("manage_admins"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    permissions = _submitted_permissions(form, user)
    selected_permissions = {key for key, enabled in permissions.items() if enabled}
    permission_groups = _permission_groups_for_manager(user)
    new_username = str(form.get("username", "")).strip()
    full_name = str(form.get("full_name", "")).strip()
    form_values = {"username": new_username, "full_name": full_name}

    with Session(engine) as s:
        target = _managed_user_or_404(s, user, user_id)
        if not new_username:
            return render(
                request, "owner/user_form.html", mode="edit", u=target,
                permission_groups=permission_groups,
                selected_permissions=selected_permissions,
                form_values=form_values,
                form_error="نام کاربری نمی‌تواند خالی باشد.",
            )
        other = s.exec(select(User).where(User.username == new_username, User.id != user_id)).first()
        if other:
            return render(
                request, "owner/user_form.html", mode="edit", u=target,
                permission_groups=permission_groups,
                selected_permissions=selected_permissions,
                form_values=form_values,
                form_error="این نام کاربری قبلاً ثبت شده است. لطفاً نام کاربری دیگری انتخاب کنید.",
            )
        target.username = new_username
        target.full_name = full_name or None
        target.permissions_json = json.dumps(permissions, ensure_ascii=False, sort_keys=True)
        _sync_legacy_permission_columns(target, permissions)
        s.add(target)
        _prune_descendant_permissions(s, target)
        s.commit()
    write_audit(engine, request, "user.update", user=user, target_type="user", target_id=user_id,
                metadata_json=json.dumps({"permissions": permissions}, ensure_ascii=False))
    return RedirectResponse("/owner/users", status_code=303)

@router.post("/api/owner/users/{user_id}/toggle-active")
async def owner_user_toggle(user_id: int, request: Request, user: User = Depends(require_permission("manage_admins"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        target = _managed_user_or_404(s, user, user_id)
        target.is_active = not target.is_active
        s.add(target)
        if not target.is_active:
            for sess in s.exec(select(UserSession).where(UserSession.user_id == user_id)).all():
                s.delete(sess)
            _deactivate_descendant_tree(s, target.id)
        s.commit()
        action = "user.activate" if target.is_active else "user.suspend"
    write_audit(engine, request, action, user=user, target_type="user", target_id=user_id)
    return RedirectResponse("/owner/users", status_code=303)

@router.post("/api/owner/users/{user_id}/delete")
async def owner_user_delete(user_id: int, request: Request, user: User = Depends(require_permission("manage_admins"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        target = _managed_user_or_404(s, user, user_id)
        target.is_deleted = True
        target.is_active = False
        s.add(target)
        for sess in s.exec(select(UserSession).where(UserSession.user_id == user_id)).all():
            s.delete(sess)
        _deactivate_descendant_tree(s, target.id)
        s.commit()
    write_audit(engine, request, "user.delete", user=user, target_type="user", target_id=user_id)
    return RedirectResponse("/owner/users", status_code=303)

@router.post("/api/owner/users/{user_id}/reset-password")
async def owner_user_reset_pw(user_id: int, request: Request, user: User = Depends(require_permission("manage_admins"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    new_pw = str(form.get("new_password", ""))
    if len(new_pw) < 4:
        raise HTTPException(400, "رمز باید حداقل ۴ کاراکتر باشد")
    with Session(engine) as s:
        target = _managed_user_or_404(s, user, user_id)
        target.password_hash = hash_password(new_pw)
        s.add(target)
        for sess in s.exec(select(UserSession).where(UserSession.user_id == user_id)).all():
            s.delete(sess)
        s.commit()
    write_audit(engine, request, "user.password_change", user=user, target_type="user", target_id=user_id)
    return RedirectResponse("/owner/users", status_code=303)

@router.get("/owner/settings", response_class=HTMLResponse)
def owner_settings(request: Request, user: User = Depends(require_permission("manage_store_settings"))):
    with Session(engine) as s:
        settings = s.exec(select(StoreSettings)).first()
    return render(request, "owner/settings.html", settings=settings)

@router.post("/api/owner/settings/update")
async def owner_settings_update(request: Request, user: User = Depends(require_permission("manage_store_settings"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    name = str(form.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "نام فروشگاه اجباری است")
    with Session(engine) as s:
        settings = s.exec(select(StoreSettings)).first()
        if not settings:
            settings = StoreSettings(name=name)
        settings.name = name
        settings.owner_name = str(form.get("owner_name", "")).strip() or None
        settings.phone = str(form.get("phone", "")).strip() or None
        settings.address = str(form.get("address", "")).strip() or None
        settings.currency = str(form.get("currency", "")).strip() or "تومان"
        paper = str(form.get("paper_size", "A5")).strip()
        if paper not in ("A4", "A5", "thermal"):
            paper = "A5"
        settings.paper_size = paper
        settings.updated_at = utcnow()
        s.add(settings)
        s.commit()
    write_audit(engine, request, "settings.update", user=user)
    return RedirectResponse("/owner/settings", status_code=303)

@router.get("/owner/audit", response_class=HTMLResponse)
def owner_audit(request: Request, user: User = Depends(require_permission("view_audit")),
                q: str = "", action: str = "", offset: int = 0):
    PAGE_SIZE = 100
    with Session(engine) as s:
        stmt = select(AuditLog).order_by(desc(AuditLog.created_at))
        if q:
            stmt = stmt.where(AuditLog.username_snapshot.like(f"%{_escape_like(q)}%", escape="\\"))
        if action:
            stmt = stmt.where(AuditLog.action == action)
        total = s.exec(select(func.count()).select_from(AuditLog)).one()
        logs = s.exec(stmt.offset(offset).limit(PAGE_SIZE)).all()
        action_target_rows = s.exec(
            select(AuditLog.action, AuditLog.target_type).distinct()
            .order_by(AuditLog.action, AuditLog.target_type)
        ).all()
        actions = sorted({row[0] for row in action_target_rows})

    # Include the target section for legacy one-character action codes so
    # separate old operations remain understandable in the filter list
    targets_by_action = {}
    for stored_action, stored_target in action_target_rows:
        targets_by_action.setdefault(stored_action, set()).add(stored_target)

    action_labels = {}
    for item in actions:
        targets = targets_by_action.get(item, set())
        nonempty_targets = {target for target in targets if target}
        target_hint = next(iter(nonempty_targets)) if len(nonempty_targets) == 1 else None
        label = audit_action_label(item, target_hint)
        if len(item or "") == 1 and item.isalpha() and len(nonempty_targets) > 1:
            label = f"عملیات قدیمی (کد {item.upper()}؛ چند بخش)"
        action_labels[item] = label

    log_action_labels = {
        log.id: audit_action_label(log.action, log.target_type) for log in logs
    }
    log_target_labels = {log.id: audit_target_label(log.target_type) for log in logs}
    return render(request, "owner/audit.html",
                  logs=logs, total=total, offset=offset, page_size=PAGE_SIZE,
                  q=q, action=action, actions=actions,
                  action_labels=action_labels,
                  log_action_labels=log_action_labels,
                  log_target_labels=log_target_labels)

@router.get("/owner/deleted-sales", response_class=HTMLResponse)
def owner_deleted_sales(request: Request, user: User = Depends(require_any_permission("view_deleted_sales", "restore_deleted_sales"))):
    with Session(engine) as s:
        rows = s.exec(select(DeletedSale).order_by(desc(DeletedSale.deleted_at))).all()
        enriched = []
        for d in rows:
            try:
                data = json.loads(d.data_json)
            except Exception:
                data = {}
            items = data.get("items", [])
            enriched.append({
                "id": d.id,
                "original_sale_id": d.original_sale_id,
                "deleted_at": d.deleted_at,
                "items_summary": "، ".join(f"{it['quantity']}× {it['product_name']}" for it in items),
                "original_created_at": data.get("sale", {}).get("created_at"),
            })
    return render(request, "owner/deleted_sales.html", deleted=enriched)

@router.post("/api/owner/deleted-sales/{did}/restore")
async def owner_restore_sale(did: int, request: Request, user: User = Depends(require_permission("restore_deleted_sales"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    with Session(engine) as s:
        d = s.get(DeletedSale, did)
        if not d:
            raise HTTPException(404, "رکورد پیدا نشد")
        try:
            data = json.loads(d.data_json)
        except Exception:
            raise HTTPException(400, "داده بک‌آپ خراب است")

        sale_info = data.get("sale", {})
        target_id = d.original_sale_id
        if s.get(Sale, target_id):
            target_id = None
        created_at = utcnow()
        if sale_info.get("created_at"):
            try:
                created_at = datetime.fromisoformat(sale_info["created_at"])
            except (ValueError, TypeError):
                pass

        sale = Sale(
            id=target_id,
            created_at=created_at,
            created_by_id=sale_info.get("created_by_id"),
            note=sale_info.get("note"),
            discount_amount=int(sale_info.get("discount_amount", 0) or 0),
            customer_id=sale_info.get("customer_id"),
            cash_paid=sale_info.get("cash_paid"),
            wallet_paid=int(sale_info.get("wallet_paid", 0) or 0),
        )
        s.add(sale)
        s.flush()
        restored_wallet_paid = int(sale_info.get("wallet_paid", 0) or 0)
        if sale_info.get("wallet_refunded_on_delete") and restored_wallet_paid > 0 and sale.customer_id:
            s.add(WalletTransaction(
                customer_id=sale.customer_id, amount=-restored_wallet_paid,
                kind="sale_restore_reversal", reference_type="sale", reference_id=sale.id,
                note=f"لغو بازپرداخت حذف و بازیابی فاکتور {sale.id}", created_by_id=user.id,
            ))

        restored_item_ids = {}
        for it in data.get("items", []):
            item = SaleItem(
                sale_id=sale.id,
                product_id=it.get("product_id"),
                product_name=it.get("product_name", "?"),
                quantity=int(it.get("quantity", 1)),
                db_unit_price=it.get("db_unit_price"),
                purchase_unit_price=it.get("purchase_unit_price"),
                inventory_deducted=bool(it.get("inventory_deducted", False)),
                manual_unit_price=int(it.get("manual_unit_price", 0)),
                discount_per_unit=int(it.get("discount_per_unit", 0)),
                discount_total=int(it.get("discount_total", 0) or 0),
                invoice_discount_share=int(it.get("invoice_discount_share", 0) or 0),
                final_line_total=(int(it["final_line_total"]) if it.get("final_line_total") is not None else None),
                final_unit_price=int(it.get("final_unit_price", 0)),
            )
            s.add(item)
            s.flush()
            if it.get("old_item_id") is not None:
                restored_item_ids[int(it["old_item_id"])] = item.id

            if item.inventory_deducted and item.product_id:
                product = s.get(Product, item.product_id)
                if product:
                    s.exec(
                        sa_update(Product).where(Product.id == product.id).values(
                            stock_quantity=Product.stock_quantity - item.quantity,
                            updated_at=utcnow(), updated_by_id=user.id,
                        ).execution_options(synchronize_session=False)
                    )
                    s.refresh(product)
                    s.add(InventoryMovement(
                        product_id=product.id, quantity_change=-item.quantity,
                        reason="sale_restored", reference_type="sale", reference_id=sale.id,
                        note=f"کسر مجدد موجودی بابت بازیابی فاکتور {sale.id}", created_by_id=user.id,
                    ))

        for iv in data.get("item_values", []):
            restored_item_id = restored_item_ids.get(int(iv.get("item_id", -1)))
            if restored_item_id:
                s.add(SaleItemValue(
                    item_id=restored_item_id,
                    column_id=iv["column_id"],
                    value=iv["value"],
                ))

        for value in data.get("values", []):
            s.add(SaleValue(
                sale_id=sale.id,
                column_id=value["column_id"],
                value=value["value"],
            ))

        s.delete(d)
        s.commit()
        restored_id = sale.id

    write_audit(engine, request, "sale.restore", user=user, target_type="sale", target_id=restored_id)
    return RedirectResponse("/owner/deleted-sales", status_code=303)

