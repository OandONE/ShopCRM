"""HTTP routes for the search domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    Depends,
    HTTPException,
    Request,
    Sale,
    SaleItem,
    SaleValue,
    Session,
    User,
    _advanced_search_export_dataset,
    _advanced_search_matching_sale_ids,
    _find_products_by_name,
    _get_columns,
    engine,
    export_response,
    number_to_persian,
    require_any_permission,
    require_permission,
    select,
    verify_csrf_header,
)

router = APIRouter()

@router.get("/api/price-to-words")
def price_to_words(price: str = "", user: User = Depends(require_any_permission("quick_sale", "full_sale"))):
    try:
        p = int(price)
    except (ValueError, TypeError):
        return {"words": ""}
    return {"words": number_to_persian(p) + " تومان"}

@router.get("/api/search-products")
def search_products(q: str = "", user: User = Depends(require_any_permission("search", "quick_sale", "full_sale", "view_products"))):
    with Session(engine) as session:
        products = _find_products_by_name(session, q)
    return [{"id": product.id, "name": product.name, "price": product.price,
             "stock_quantity": product.stock_quantity} for product in products]

@router.get("/api/search-products/export/{file_format}")
def search_products_export(file_format: str, q: str = "", user: User = Depends(require_any_permission("search", "quick_sale", "full_sale", "view_products"))):
    if file_format not in {"csv", "xlsx"}:
        raise HTTPException(404, "فرمت خروجی پشتیبانی نمی‌شود")
    with Session(engine) as session:
        products = _find_products_by_name(session, q)
    headers = ["شناسه کالا", "نام کالا", "قیمت فروش", "موجودی"]
    rows = [[product.id, product.name, product.price, product.stock_quantity] for product in products]
    return export_response(headers, rows, "product-search", file_format, sheet_name="جستجوی کالا")

@router.get("/api/columns")
def list_columns(user: User = Depends(require_any_permission("quick_sale", "full_sale", "search", "view_sales", "view_current_columns"))):
    with Session(engine) as s:
        cols = _get_columns(s)
        result = [
            {"id": c.id, "name": c.name, "type": c.type, "options": c.options, "scope": c.scope}
            for c in cols
        ]
    # Virtual fields for items
    result += [
        {"id": "item:product_name",      "name": "محصول",         "type": "text",   "options": None, "scope": "item"},
        {"id": "item:db_unit_price",     "name": "قیمت دیتابیس",  "type": "number", "options": None, "scope": "item"},
        {"id": "item:manual_unit_price", "name": "قیمت فروش",     "type": "number", "options": None, "scope": "item"},
        {"id": "item:discount_per_unit", "name": "تخفیف هر واحد", "type": "number", "options": None, "scope": "item"},
        {"id": "item:discount_total", "name": "تخفیف کل ردیف", "type": "number", "options": None, "scope": "item"},
        {"id": "item:quantity",          "name": "تعداد",         "type": "number", "options": None, "scope": "item"},
    ]
    return result

@router.post("/api/search-advanced")
async def search_advanced(request: Request, user: User = Depends(require_permission("search"))):
    verify_csrf_header(request)
    body = await request.json()
    filters = body.get("filters", []) if isinstance(body, dict) else []
    if not isinstance(filters, list):
        raise HTTPException(400, "ساختار فیلترها معتبر نیست")
    with Session(engine) as session:
        sale_ids = _advanced_search_matching_sale_ids(session, filters)
        out = []
        sale_cols = {column.id: column.name for column in _get_columns(session, scope="sale")}
        for sale_id in sale_ids[:100]:
            sale = session.get(Sale, sale_id)
            if not sale:
                continue
            items = session.exec(select(SaleItem).where(SaleItem.sale_id == sale_id)).all()
            values = session.exec(select(SaleValue).where(SaleValue.sale_id == sale_id)).all()
            data = {sale_cols.get(value.column_id, "?"): value.value for value in values}
            out.append({
                "sale_id": sale_id,
                "items_summary": "، ".join(f"{item.quantity}× {item.product_name}" for item in items),
                "data": data,
            })
        return out

@router.post("/api/search-advanced/export.csv")
async def search_advanced_export_csv(request: Request, user: User = Depends(require_permission("search"))):
    verify_csrf_header(request)
    body = await request.json()
    filters = body.get("filters", []) if isinstance(body, dict) else []
    if not isinstance(filters, list):
        raise HTTPException(400, "ساختار فیلترها معتبر نیست")
    headers, rows = _advanced_search_export_dataset(filters)
    return export_response(headers, rows, "advanced-search", "csv", sheet_name="جستجو")

@router.post("/api/search-advanced/export.xlsx")
async def search_advanced_export_xlsx(request: Request, user: User = Depends(require_permission("search"))):
    verify_csrf_header(request)
    body = await request.json()
    filters = body.get("filters", []) if isinstance(body, dict) else []
    if not isinstance(filters, list):
        raise HTTPException(400, "ساختار فیلترها معتبر نیست")
    headers, rows = _advanced_search_export_dataset(filters)
    return export_response(headers, rows, "advanced-search", "xlsx", sheet_name="جستجو")

