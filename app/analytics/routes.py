"""FastAPI routes for the ShopCRM advanced analytics subsystem"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlmodel import Session, select

from ..models import SavedAnalysis, User
from ..export_utils import export_response, export_workbook_response
from .engine import (
    AnalyticsValidationError,
    get_field_catalog,
    normalize_config,
    run_analysis,
)


def _json_response(payload: dict, *, download: bool = False) -> Response:
    content = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    headers = {}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="shopcrm-analytics.json"'
    return Response(content=content, media_type="application/json; charset=utf-8", headers=headers)


def build_analytics_router(*, engine, render, require_permission, verify_csrf_header):
    router = APIRouter()
    reports_permission = require_permission("view_analytics")

    @router.get("/analytics", response_class=HTMLResponse)
    def analytics_page(request: Request, user: User = Depends(reports_permission)):
        return render(request, "analytics.html")

    @router.get("/api/analytics/fields")
    def analytics_fields(user: User = Depends(reports_permission)):
        with Session(engine) as session:
            return get_field_catalog(
                session,
                can_view_purchase_cost=user.has_permission("view_purchase_cost"),
            )

    def _run(body: dict, user: User, *, include_all_groups: bool = False) -> dict:
        config = body.get("config", body) if isinstance(body, dict) else body
        try:
            with Session(engine) as session:
                return run_analysis(
                    session,
                    config,
                    can_view_purchase_cost=user.has_permission("view_purchase_cost"),
                    include_all_groups=include_all_groups,
                )
        except AnalyticsValidationError as exc:
            raise HTTPException(400, str(exc))

    @router.post("/api/analytics/run")
    async def analytics_run(request: Request, user: User = Depends(reports_permission)):
        verify_csrf_header(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "بدنهٔ درخواست JSON معتبر نیست")
        result = _run(body, user)
        return _json_response(result)

    @router.post("/api/analytics/export.json")
    async def analytics_export_json(request: Request, user: User = Depends(reports_permission)):
        verify_csrf_header(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "بدنهٔ درخواست JSON معتبر نیست")
        return _json_response(_run(body, user, include_all_groups=True), download=True)

    def _analysis_export_tables(result: dict):
        current = result.get("current") or {}
        comparison = result.get("comparison") or {}
        current_rows = current.get("rows") or []
        comparison_rows = comparison.get("rows") or []
        current_values = {str(row.get("label", "")): row.get("value") for row in current_rows}
        comparison_values = {str(row.get("label", "")): row.get("value") for row in comparison_rows}
        labels = list(current_values)
        labels.extend(label for label in comparison_values if label not in current_values)
        detail_headers = ["گروه", "مقدار بازهٔ فعلی"]
        if result.get("comparison"):
            detail_headers.append("مقدار بازهٔ مقایسه")
        detail_rows = []
        for label in labels:
            row = [label, current_values.get(label)]
            if result.get("comparison"):
                row.append(comparison_values.get(label))
            detail_rows.append(row)

        metric_label = (result.get("metric") or {}).get("label", "")
        config = result.get("config") or {}
        summary_rows = [
            ["مجموعه داده", result.get("dataset_label", "")],
            ["معیار", metric_label],
            ["گروه‌بندی", result.get("group_by_label", "")],
            ["شروع بازهٔ فعلی", current.get("date_from", config.get("date_from", ""))],
            ["پایان بازهٔ فعلی", current.get("date_to", config.get("date_to", ""))],
            ["مجموع بازهٔ فعلی", current.get("total")],
        ]
        if comparison:
            summary_rows.extend([
                ["شروع بازهٔ مقایسه", comparison.get("date_from", config.get("compare_from", ""))],
                ["پایان بازهٔ مقایسه", comparison.get("date_to", config.get("compare_to", ""))],
                ["مجموع بازهٔ مقایسه", comparison.get("total")],
                ["تغییر نسبت به بازهٔ مقایسه", comparison.get("difference")],
                ["درصد تغییر", comparison.get("percentage_change")],
            ])
        return summary_rows, detail_headers, detail_rows

    @router.post("/api/analytics/export.csv")
    async def analytics_export_csv(request: Request, user: User = Depends(reports_permission)):
        verify_csrf_header(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "بدنهٔ درخواست JSON معتبر نیست")
        result = _run(body, user, include_all_groups=True)
        summary_rows, detail_headers, detail_rows = _analysis_export_tables(result)
        headers = ["نوع", "عنوان", "مقدار بازهٔ فعلی"]
        if result.get("comparison"):
            headers.append("مقدار بازهٔ مقایسه")
        rows = [["خلاصه", label, value] + ([""] if result.get("comparison") else []) for label, value in summary_rows]
        for detail in detail_rows:
            rows.append(["جزئیات"] + detail)
        return export_response(headers, rows, "shopcrm-analytics", "csv", sheet_name="تحلیل")

    @router.post("/api/analytics/export.xlsx")
    async def analytics_export_xlsx(request: Request, user: User = Depends(reports_permission)):
        verify_csrf_header(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "بدنهٔ درخواست JSON معتبر نیست")
        result = _run(body, user, include_all_groups=True)
        summary_rows, detail_headers, detail_rows = _analysis_export_tables(result)
        return export_workbook_response([
            ("خلاصه", ["عنوان", "مقدار"], summary_rows),
            ("جزئیات تحلیل", detail_headers, detail_rows),
        ], "shopcrm-analytics")

    @router.get("/api/analytics/saved")
    def analytics_saved_list(user: User = Depends(reports_permission)):
        with Session(engine) as session:
            rows = session.exec(
                select(SavedAnalysis)
                .where(SavedAnalysis.user_id == user.id)
                .order_by(SavedAnalysis.updated_at.desc(), SavedAnalysis.id.desc())
            ).all()
        return [{
            "id": row.id,
            "name": row.name,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        } for row in rows]

    @router.post("/api/analytics/saved")
    async def analytics_saved_create(request: Request, user: User = Depends(reports_permission)):
        verify_csrf_header(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "بدنهٔ درخواست JSON معتبر نیست")
        if not isinstance(body, dict):
            raise HTTPException(400, "اطلاعات تحلیل ذخیره‌شده معتبر نیست")
        name = str(body.get("name", "")).strip()
        if not name or len(name) > 80:
            raise HTTPException(400, "نام تحلیل باید بین ۱ تا ۸۰ نویسه باشد")
        try:
            config = normalize_config(body.get("config"))
            if config["metric"] in {"purchase_cost", "estimated_profit"} and not user.has_permission("view_purchase_cost"):
                raise AnalyticsValidationError("به معیار انتخاب‌شده دسترسی ندارید")
        except AnalyticsValidationError as exc:
            raise HTTPException(400, str(exc))

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with Session(engine) as session:
            saved_id = body.get("id")
            saved = None
            if saved_id is not None:
                try:
                    saved_id = int(saved_id)
                except (TypeError, ValueError):
                    raise HTTPException(400, "شناسهٔ تحلیل معتبر نیست")
                saved = session.exec(select(SavedAnalysis).where(
                    SavedAnalysis.id == saved_id,
                    SavedAnalysis.user_id == user.id,
                )).first()
                if not saved:
                    raise HTTPException(404, "تحلیل ذخیره‌شده پیدا نشد")
                saved.name = name
                saved.config_json = json.dumps(config, ensure_ascii=False)
                saved.updated_at = now
            else:
                saved = SavedAnalysis(
                    user_id=user.id,
                    name=name,
                    config_json=json.dumps(config, ensure_ascii=False),
                    created_at=now,
                    updated_at=now,
                )
                session.add(saved)
            session.commit()
            session.refresh(saved)
            return {"id": saved.id, "name": saved.name}

    @router.get("/api/analytics/saved/{analysis_id}")
    def analytics_saved_get(analysis_id: int, user: User = Depends(reports_permission)):
        with Session(engine) as session:
            saved = session.exec(
                select(SavedAnalysis).where(
                    SavedAnalysis.id == analysis_id,
                    SavedAnalysis.user_id == user.id,
                )
            ).first()
        if not saved:
            raise HTTPException(404, "تحلیل ذخیره‌شده پیدا نشد")
        try:
            config = json.loads(saved.config_json)
        except (TypeError, ValueError):
            raise HTTPException(500, "تنظیمات تحلیل ذخیره‌شده قابل خواندن نیست")
        return {"id": saved.id, "name": saved.name, "config": config}

    @router.delete("/api/analytics/saved/{analysis_id}")
    async def analytics_saved_delete(analysis_id: int, request: Request, user: User = Depends(reports_permission)):
        verify_csrf_header(request)
        with Session(engine) as session:
            saved = session.exec(
                select(SavedAnalysis).where(
                    SavedAnalysis.id == analysis_id,
                    SavedAnalysis.user_id == user.id,
                )
            ).first()
            if not saved:
                raise HTTPException(404, "تحلیل ذخیره‌شده پیدا نشد")
            session.delete(saved)
            session.commit()
        return {"ok": True}

    return router
