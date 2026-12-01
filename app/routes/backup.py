"""HTTP routes for the backup domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    DATABASE_PATH,
    Depends,
    FileResponse,
    HTMLResponse,
    HTTPException,
    RedirectResponse,
    Request,
    SESSION_COOKIE,
    SQLModel,
    User,
    _migrate_legacy_schema,
    engine,
    os,
    render,
    require_permission,
    sqlite3,
    verify_csrf,
    write_audit,
)

router = APIRouter()

@router.get("/backup", response_class=HTMLResponse)
def backup_page(request: Request, user: User = Depends(require_permission("manage_backup"))):
    return render(request, "backup.html")

@router.get("/api/backup/download")
def download_backup(request: Request, user: User = Depends(require_permission("manage_backup"))):
    write_audit(engine, request, "backup.download", user=user)
    return FileResponse(str(DATABASE_PATH), filename="backup.db")

@router.post("/api/backup/restore")
async def restore_backup(request: Request, user: User = Depends(require_permission("manage_backup"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    file = form["file"]
    if not hasattr(file, "read"):
        raise HTTPException(400, "فایل نامعتبر است")
    content = await file.read()  # type: ignore
    if not content:
        raise HTTPException(400, "فایل خالی است")

    tmp = DATABASE_PATH.with_name(
        DATABASE_PATH.name + ".restore.tmp"
    )
    with open(tmp, "wb") as f:
        f.write(content)
    try:
        conn = sqlite3.connect(str(tmp))
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        conn.close()
    except sqlite3.DatabaseError:
        os.remove(tmp)
        raise HTTPException(400, "فایل بک‌آپ معتبر نیست")

    write_audit(engine, request, "backup.restore", user=user)

    engine.dispose()
    os.replace(tmp, DATABASE_PATH)
    engine.dispose()
    SQLModel.metadata.create_all(engine)
    _migrate_legacy_schema()

    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp

