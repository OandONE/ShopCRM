"""HTTP routes for the reports domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    Depends,
    HTMLResponse,
    HTTPException,
    Request,
    Session,
    User,
    _reports_export_snapshot,
    _reports_snapshot,
    engine,
    render,
    require_permission,
)

router = APIRouter()

@router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, user: User = Depends(require_permission("view_reports"))):
    return render(request, "reports.html")

@router.get("/api/reports/data")
def reports_data(request: Request, user: User = Depends(require_permission("view_reports"))):
    with Session(engine) as session:
        return _reports_snapshot(session)

@router.get("/api/reports/export/{file_format}")
def reports_export(file_format: str, user: User = Depends(require_permission("view_reports"))):
    if file_format not in {"csv", "xlsx"}:
        raise HTTPException(404, "فرمت خروجی پشتیبانی نمی‌شود")
    return _reports_export_snapshot(file_format)

