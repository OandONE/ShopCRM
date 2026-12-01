"""HTTP routes for the customers domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    Customer,
    Depends,
    HTMLResponse,
    HTTPException,
    RedirectResponse,
    Request,
    Sale,
    SaleReturn,
    Session,
    User,
    WalletTransaction,
    _wallet_balance,
    desc,
    engine,
    func,
    json,
    render,
    require_any_permission,
    require_permission,
    select,
    utcnow,
    verify_csrf,
    write_audit,
)

router = APIRouter()

@router.get("/customers", response_class=HTMLResponse)
def customers_page(request: Request, user: User = Depends(require_any_permission("view_customers", "create_customer"))):
    with Session(engine) as s:
        customers = (s.exec(select(Customer).order_by(Customer.full_name, Customer.id)).all()
                     if user.has_permission("view_customers") else [])
        balances = {customer.id: _wallet_balance(s, customer.id) for customer in customers}
    return render(request, "customers.html", customers=customers, balances=balances,
                  can_view_customers=user.has_permission("view_customers"))

@router.get("/customers/{customer_id}", response_class=HTMLResponse)
def customer_detail_page(customer_id: int, request: Request, user: User = Depends(require_permission("view_customers"))):
    with Session(engine) as s:
        customer = s.get(Customer, customer_id)
        if not customer:
            raise HTTPException(404, "مشتری پیدا نشد")
        balance = _wallet_balance(s, customer_id)
        transactions = s.exec(
            select(WalletTransaction).where(WalletTransaction.customer_id == customer_id)
            .order_by(desc(WalletTransaction.created_at), desc(WalletTransaction.id)).limit(250)
        ).all()
        actors = {tx.id: (s.get(User, tx.created_by_id).username if tx.created_by_id and s.get(User, tx.created_by_id) else "-") for tx in transactions}
        sales = s.exec(select(Sale).where(Sale.customer_id == customer_id).order_by(desc(Sale.id)).limit(30)).all()
    return render(request, "customer_detail.html", customer=customer, balance=balance,
                  transactions=transactions, actors=actors, sales=sales)

@router.get("/api/customers/options")
def customer_options(user: User = Depends(require_any_permission("view_customers", "quick_sale", "full_sale", "edit_sale"))):
    with Session(engine) as s:
        customers = s.exec(select(Customer).where(Customer.is_active == True)
                            .order_by(Customer.full_name)).all()
        balance_rows = s.exec(
            select(WalletTransaction.customer_id,
                   func.coalesce(func.sum(WalletTransaction.amount), 0))
            .group_by(WalletTransaction.customer_id)
        ).all()
        balances = {customer_id: int(balance or 0) for customer_id, balance in balance_rows}
        return [{"id": c.id, "full_name": c.full_name, "phone": c.phone or "",
                 "notes": c.notes or "", "balance": balances.get(c.id, 0)} for c in customers]

@router.post("/api/customers/create")
async def create_customer(request: Request, user: User = Depends(require_permission("create_customer"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    full_name = str(form.get("full_name", "")).strip()[:180]
    phone = str(form.get("phone", "")).strip()[:40] or None
    address = str(form.get("address", "")).strip()[:1000] or None
    notes = str(form.get("notes", "")).strip()[:2000] or None
    if not full_name:
        raise HTTPException(400, "نام مشتری الزامی است")
    with Session(engine) as s:
        customer = Customer(full_name=full_name, phone=phone, address=address, notes=notes,
                            created_by_id=user.id, updated_at=utcnow())
        s.add(customer)
        s.commit()
        customer_id = customer.id
    write_audit(engine, request, "customer.create", user=user, target_type="customer",
                target_id=customer_id, metadata_json=json.dumps({"full_name": full_name}, ensure_ascii=False))
    return RedirectResponse(f"/customers/{customer_id}", status_code=303)

@router.post("/api/customers/{customer_id}/update")
async def update_customer(customer_id: int, request: Request, user: User = Depends(require_permission("edit_customer"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    full_name = str(form.get("full_name", "")).strip()[:180]
    if not full_name:
        raise HTTPException(400, "نام مشتری الزامی است")
    with Session(engine) as s:
        customer = s.get(Customer, customer_id)
        if not customer:
            raise HTTPException(404, "مشتری پیدا نشد")
        customer.full_name = full_name
        customer.phone = str(form.get("phone", "")).strip()[:40] or None
        customer.address = str(form.get("address", "")).strip()[:1000] or None
        customer.notes = str(form.get("notes", "")).strip()[:2000] or None
        customer.updated_at = utcnow()
        s.add(customer)
        s.commit()
    write_audit(engine, request, "customer.update", user=user, target_type="customer", target_id=customer_id)
    return RedirectResponse(f"/customers/{customer_id}", status_code=303)

@router.post("/api/customers/{customer_id}/topup")
async def customer_wallet_topup(customer_id: int, request: Request, user: User = Depends(require_permission("topup_wallet"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    try:
        amount = int(str(form.get("amount", "0")).replace(",", "").strip())
    except (ValueError, TypeError):
        raise HTTPException(400, "مبلغ شارژ نامعتبر است")
    if amount <= 0:
        raise HTTPException(400, "مبلغ شارژ باید بیشتر از صفر باشد")
    note = str(form.get("note", "")).strip()[:1000] or "شارژ کیف پول"
    with Session(engine) as s:
        customer = s.get(Customer, customer_id)
        if not customer:
            raise HTTPException(404, "مشتری پیدا نشد")
        tx = WalletTransaction(customer_id=customer_id, amount=amount, kind="topup",
                               reference_type="topup", note=note, created_by_id=user.id)
        s.add(tx)
        s.commit()
        new_balance = _wallet_balance(s, customer_id)
    write_audit(engine, request, "wallet.topup", user=user, target_type="customer", target_id=customer_id,
                metadata_json=json.dumps({"amount": amount, "balance_after": new_balance}, ensure_ascii=False))
    return RedirectResponse(f"/customers/{customer_id}", status_code=303)

@router.get("/wallet/returns", response_class=HTMLResponse)
def wallet_return_queue(request: Request, user: User = Depends(require_any_permission("view_wallet_returns", "approve_wallet_returns"))):
    with Session(engine) as s:
        pending = s.exec(select(SaleReturn).where(SaleReturn.refund_method.is_(None))
                          .order_by(desc(SaleReturn.created_at))).all()
        rows = []
        for ret in pending:
            sale = s.get(Sale, ret.sale_id)
            customer = s.get(Customer, sale.customer_id) if sale and sale.customer_id else None
            rows.append({"return": ret, "sale": sale, "customer": customer})
    return render(request, "wallet_returns.html", rows=rows)

@router.post("/api/owner/wallet-returns/{return_id}/approve")
async def approve_wallet_return(return_id: int, request: Request, user: User = Depends(require_permission("approve_wallet_returns"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    method = str(form.get("refund_method", "")).strip()
    if method not in ("cash", "wallet"):
        raise HTTPException(400, "روش بازپرداخت نامعتبر است")
    with Session(engine) as s:
        ret = s.get(SaleReturn, return_id)
        if not ret:
            raise HTTPException(404, "مرجوعی پیدا نشد")
        if ret.refund_method is not None:
            raise HTTPException(400, "روش بازپرداخت این مرجوعی قبلاً تعیین شده است")
        sale = s.get(Sale, ret.sale_id)
        if not sale:
            raise HTTPException(400, "فاکتور اصلی پیدا نشد")
        customer = s.get(Customer, sale.customer_id) if sale.customer_id else None
        if method == "wallet":
            if not customer:
                raise HTTPException(400, "این فاکتور به حساب مشتری متصل نیست؛ بازپرداخت کیف پول ممکن نیست")
            if ret.total_refund > 0:
                s.add(WalletTransaction(customer_id=customer.id, amount=ret.total_refund, kind="sale_return",
                                        reference_type="sale_return", reference_id=ret.id,
                                        note=f"بازپرداخت مرجوعی فاکتور {sale.id}", created_by_id=user.id))
        ret.refund_method = method
        ret.approved_by_id = user.id
        ret.approved_at = utcnow()
        s.add(ret)
        s.commit()
    write_audit(engine, request, "wallet.return_approved", user=user, target_type="sale_return", target_id=return_id,
                metadata_json=json.dumps({"refund_method": method}, ensure_ascii=False))
    return RedirectResponse("/wallet/returns", status_code=303)

