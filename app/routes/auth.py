"""HTTP routes for the auth domain"""
from __future__ import annotations

from fastapi import APIRouter
from ..main import (
    Depends,
    HTMLResponse,
    RedirectResponse,
    Request,
    SESSION_COOKIE,
    SESSION_COOKIE_SAMESITE,
    SESSION_COOKIE_SECURE,
    SESSION_DAYS,
    Session,
    User,
    UserSession,
    _client_ip,
    _safe_next,
    engine,
    get_current_user,
    hash_password,
    login_limiter,
    render,
    require_user,
    secrets,
    select,
    timedelta,
    utcnow,
    verify_csrf,
    verify_password,
    write_audit,
)

router = APIRouter()

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "", error: str = ""):
    user = get_current_user(request)
    safe_next = _safe_next(next)
    if user:
        return RedirectResponse(safe_next, status_code=303)
    return render(request, "login.html", error=error, next=safe_next)

@router.post("/login")
async def login(request: Request, next: str = ""):
    ip = _client_ip(request)
    if not login_limiter.is_allowed(ip):
        write_audit(engine, request, "user.login_failed", success=False,
                    error_message=f"rate limited ({ip})")
        return render(request, "login.html", status_code=429,
                      error="تعداد تلاش زیاد. کمی صبر کنید.",
                      next=_safe_next(next))

    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))

    session_token = None
    authed_user = None
    err = "نام کاربری یا رمز اشتباه"

    with Session(engine) as s:
        user = s.exec(select(User).where(User.username == username)).first()
        if user and user.is_deleted:
            err = "این حساب حذف شده"
        elif user and not user.is_active:
            err = "این حساب تعلیق شده"
        elif user and verify_password(password, user.password_hash):
            if not user.password_hash.startswith("pbkdf2$"):
                user.password_hash = hash_password(password)
            sess = UserSession(
                token=secrets.token_urlsafe(32),
                user_id=user.id,
                csrf_token=secrets.token_urlsafe(24),
                expires_at=utcnow() + timedelta(days=SESSION_DAYS),
            )
            s.add(sess)
            s.add(user)
            s.commit()
            session_token = sess.token
            authed_user = user

    if session_token and authed_user:
        login_limiter.reset(ip)
        write_audit(engine, request, "user.login", user=authed_user)
        resp = RedirectResponse(_safe_next(next), status_code=303)
        resp.set_cookie(
            SESSION_COOKIE,
            session_token,
            httponly=True,
            secure=SESSION_COOKIE_SECURE,
            samesite=SESSION_COOKIE_SAMESITE,
            max_age=SESSION_DAYS * 24 * 3600
        )
        return resp

    login_limiter.record(ip)
    write_audit(engine, request, "user.login_failed",
                username=username or "(empty)", success=False, error_message=err)
    return render(request, "login.html", status_code=401, error=err, next=_safe_next(next))

@router.get("/logout")
def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    user = get_current_user(request)
    if token:
        with Session(engine) as s:
            sess = s.exec(select(UserSession).where(UserSession.token == token)).first()
            if sess:
                s.delete(sess)
                s.commit()
    if user:
        write_audit(engine, request, "user.logout", user=user)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp

@router.get("/me/password", response_class=HTMLResponse)
def me_password_page(request: Request, user: User = Depends(require_user), msg: str = "", err: str = ""):
    return render(request, "me_password.html", msg=msg, err=err)

@router.post("/me/password")
async def me_password_submit(request: Request, user: User = Depends(require_user)):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    current = str(form.get("current_password", ""))
    new_pw = str(form.get("new_password", ""))
    confirm = str(form.get("confirm_password", ""))

    if new_pw != confirm:
        return render(request, "me_password.html", status_code=400, err="رمز جدید و تکرارش یکسان نیستند")
    if len(new_pw) < 4:
        return render(request, "me_password.html", status_code=400, err="رمز جدید باید حداقل ۴ کاراکتر باشد")

    with Session(engine) as s:
        u = s.get(User, user.id)
        if not u or not verify_password(current, u.password_hash):
            write_audit(engine, request, "user.password_change", user=user, success=False,
                        error_message="current password wrong")
            return render(request, "me_password.html", status_code=400, err="رمز فعلی اشتباه است")
        u.password_hash = hash_password(new_pw)
        s.add(u)
        s.commit()

    write_audit(engine, request, "user.password_change", user=user, target_type="user", target_id=user.id)
    return RedirectResponse("/me/password?msg=ok", status_code=303)

