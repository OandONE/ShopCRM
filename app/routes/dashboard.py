"""HTTP routes for the dashboard domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    CustomStockAlert,
    Depends,
    HTMLResponse,
    Product,
    Request,
    Session,
    StoreSettings,
    User,
    _get_columns,
    engine,
    render,
    require_permission,
    require_user,
    select,
    verify_password,
)

router = APIRouter()

@router.get("/", response_class=HTMLResponse)
def index(request: Request, user: User = Depends(require_user)):
    with Session(engine) as s:
        settings = s.exec(select(StoreSettings)).first()
        low_stock_products = []
        low_count = 0
        custom_count = 0
        custom_preview = []
        if user.has_permission("view_low_stock"):
            products = s.exec(select(Product).where(Product.is_active == True)).all()
            for p in products:
                if p.low_stock_ignored:
                    continue
                thresh = p.low_stock_threshold or 0
                if p.stock_quantity <= thresh:
                    low_stock_products.append(p)
            low_count = len(low_stock_products)
            low_stock_products = sorted(low_stock_products, key=lambda x: x.stock_quantity)[:4]
            # Custom alerts
            customs = s.exec(select(CustomStockAlert).where(CustomStockAlert.is_ignored == False)).all()
            custom_count = len(customs)
            custom_preview = customs[:3]
    is_default_pw = False
    if user.role == "owner" and user.username == "owner":
        is_default_pw = verify_password("owner", user.password_hash)
    return render(request, "index.html",
                  settings=settings,
                  is_default_pw=is_default_pw,
                  low_stock_count=low_count,
                  low_stock_preview=low_stock_products,
                  custom_alert_count=custom_count,
                  custom_alert_preview=custom_preview)

@router.get("/quick", response_class=HTMLResponse)
def quick_form(request: Request, user: User = Depends(require_permission("quick_sale"))):
    with Session(engine) as s:
        sale_cols = _get_columns(s, default_only=True, scope="sale")
        item_cols = _get_columns(s, scope="item")
    return render(request, "quick.html",
                  form_kind="quick", sale_columns=sale_cols, item_columns=item_cols)

@router.get("/full", response_class=HTMLResponse)
def full_form(request: Request, user: User = Depends(require_permission("full_sale"))):
    with Session(engine) as s:
        sale_cols = _get_columns(s, scope="sale")
        item_cols = _get_columns(s, scope="item")
    return render(request, "full.html",
                  form_kind="full", sale_columns=sale_cols, item_columns=item_cols)

@router.get("/search", response_class=HTMLResponse)
def search_page(request: Request, user: User = Depends(require_permission("search"))):
    return render(request, "search.html")

@router.get("/product-search", response_class=HTMLResponse)
def product_search_page(request: Request, user: User = Depends(require_permission("search"))):
    return render(request, "simple_search.html")

@router.get("/shortcuts", response_class=HTMLResponse)
def shortcuts_page(request: Request, user: User = Depends(require_user)):
    return render(request, "shortcuts.html")

