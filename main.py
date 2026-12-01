from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from sqlmodel import SQLModel, Session, create_engine, select, func
from sqlalchemy import Float, cast, desc, update as sa_update, and_, or_, exists
from sqlalchemy.exc import IntegrityError
from permissions import PERMISSION_GROUPS, PERMISSION_KEYS, PERMISSION_LABELS
from models import (
    User, UserSession, StoreSettings, AuditLog,
    BulkPriceUpdateOperation, BulkPriceUpdateItem,
    Column, Product, Category, ProductCategoryLink, ProductPriceHistory, InventoryMovement,
    Sale, SaleValue, SaleItem, SaleItemValue, DeletedSale,
    SaleReturn, SaleReturnItem, Customer, WalletTransaction,
    CustomStockAlert, Supplier, StockEntry, StockEntryItem, StockEntryHistory,
)
from shopcrm_analytics import build_analytics_router
from rate_limit import RateLimiter
from export_utils import export_response, export_workbook_response
from audit import write_audit, audit_action_label, audit_target_label
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import uvicorn, hashlib, hmac, secrets, io, csv, os, json, sqlite3, re, unicodedata
from html import escape as html_escape
from pathlib import Path
from sqlalchemy.engine import URL


# Configuration

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"


DEFAULT_CONFIG = {
    "app": {
        "title": "ShopCRM"
    },

    "server": {
        "host": "127.0.0.1",
        "port": 8080,
        "reload": False,
        "log_level": "info"
    },

    "database": {
        "path": "database.db",
        "timeout_seconds": 30
    },

    "paths": {
        "templates": "templates",
        "static": "static"
    },

    "session": {
        "cookie_name": "shopcrm_session",
        "days": 7,
        "secure": False,
        "samesite": "lax"
    },

    "login_rate_limit": {
        "max_attempts": 5,
        "window_minutes": 15,
        "cleanup_minutes": 30
    },

    "cors": {
        "allow_origins": []
    }
}


def _merge_config(defaults: dict, custom: dict) -> dict:
    """Merge user configuration with defaults recursively"""
    result = defaults.copy()

    for key, value in custom.items():
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(value, dict)
        ):
            result[key] = _merge_config(result[key], value)
        else:
            result[key] = value

    return result


def _load_config() -> dict:
    """Load configuration file or use defaults"""

    try:
        with CONFIG_PATH.open("r", encoding="utf-8") as file:
            custom_config = json.load(file)

    except FileNotFoundError:
        custom_config = {}

    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Invalid configuration file: {CONFIG_PATH}"
        ) from exc

    if not isinstance(custom_config, dict):
        raise RuntimeError("Configuration must be a JSON object.")

    return _merge_config(DEFAULT_CONFIG, custom_config)


CONFIG = _load_config()


def _resolve_path(path: str) -> Path:
    """Resolve relative paths from the project directory"""
    path = Path(path).expanduser()

    if not path.is_absolute():
        path = BASE_DIR / path

    return path.resolve()


# Server
SERVER_HOST = str(CONFIG["server"]["host"])
SERVER_PORT = int(CONFIG["server"]["port"])
SERVER_RELOAD = bool(CONFIG["server"]["reload"])
SERVER_LOG_LEVEL = str(CONFIG["server"]["log_level"])


# Database
DATABASE_PATH = _resolve_path(CONFIG["database"]["path"])
DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(
    URL.create(
        "sqlite",
        database=str(DATABASE_PATH)
    ),
    connect_args={
        "check_same_thread": False,
        "timeout": float(CONFIG["database"]["timeout_seconds"])
    }
)


# Directories
TEMPLATES_DIR = _resolve_path(CONFIG["paths"]["templates"])
STATIC_DIR = _resolve_path(CONFIG["paths"]["static"])

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


# Session
SESSION_COOKIE = str(CONFIG["session"]["cookie_name"])
SESSION_DAYS = int(CONFIG["session"]["days"])

SESSION_COOKIE_SECURE = bool(CONFIG["session"]["secure"])
SESSION_COOKIE_SAMESITE = str(CONFIG["session"]["samesite"])


# Login rate limit
login_limiter = RateLimiter(
    max_attempts=int(CONFIG["login_rate_limit"]["max_attempts"]),
    window_minutes=int(CONFIG["login_rate_limit"]["window_minutes"]),
    cleanup_minutes=int(CONFIG["login_rate_limit"]["cleanup_minutes"])
)


# CORS
CORS_ORIGINS = CONFIG["cors"]["allow_origins"] or [
    f"http://127.0.0.1:{SERVER_PORT}",
    f"http://localhost:{SERVER_PORT}"
]

ITEM_FIELDS = {"product_name", "db_unit_price", "manual_unit_price", "discount_per_unit", "discount_total", "quantity"}


def _migrate_legacy_schema() -> None:
    """Additive SQLite migrations for databases created by older ShopCRM versions."""
    additions = {
        "user": {
            "can_view_purchase_cost": "BOOLEAN NOT NULL DEFAULT 0",
            "parent_user_id": "INTEGER REFERENCES user(id)",
            "permissions_json": "TEXT NOT NULL DEFAULT '{}'",
        },
        "storesettings": {
            "paper_size": "TEXT NOT NULL DEFAULT 'A5'",
            "return_deduction_percent": "INTEGER NOT NULL DEFAULT 15",
            "near_border_percent": "INTEGER NOT NULL DEFAULT 10",
        },
        "product": {
            "purchase_price": "INTEGER",
            "stock_quantity": "INTEGER NOT NULL DEFAULT 0",
            "low_stock_threshold": "INTEGER NOT NULL DEFAULT 0",
            "low_stock_ignored": "BOOLEAN NOT NULL DEFAULT 0",
            "is_active": "BOOLEAN NOT NULL DEFAULT 1",
        },
        "productpricehistory": {
            "old_purchase_price": "INTEGER",
            "new_purchase_price": "INTEGER",
        },
        "sale": {
            "discount_amount": "INTEGER NOT NULL DEFAULT 0",
            "customer_id": "INTEGER REFERENCES customer(id)",
            "cash_paid": "INTEGER",
            "wallet_paid": "INTEGER NOT NULL DEFAULT 0",
        },
        "salereturn": {
            "refund_method": "TEXT",
            "approved_by_id": "INTEGER REFERENCES user(id)",
            "approved_at": "DATETIME",
        },
        "saleitem": {
            "purchase_unit_price": "INTEGER",
            "inventory_deducted": "BOOLEAN NOT NULL DEFAULT 0",
            "discount_total": "INTEGER NOT NULL DEFAULT 0",
            "invoice_discount_share": "INTEGER NOT NULL DEFAULT 0",
            "final_line_total": "INTEGER",
        },
    }
    with engine.begin() as conn:
        for table, columns in additions.items():
            present = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info('{table}')").fetchall()}
            for column, ddl in columns.items():
                if column not in present:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_user_parent_user_id ON user(parent_user_id)"
        )


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert Gregorian date to Jalali (Persian) date."""
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621
    if gm > 2:
        gy2 = gy + 1
    else:
        gy2 = gy
    days = (365 * gy) + ((gy2 + 3) // 4) - ((gy2 + 99) // 100) + ((gy2 + 399) // 400) - 80 + gd + g_d_m[gm - 1]
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + days // 31
        jd = 1 + (days % 31)
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def format_jalali_tehran(dt: datetime) -> str:
    """Format a naive-UTC datetime as Jalali date + Tehran time."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    tehran = dt.astimezone(ZoneInfo("Asia/Tehran"))
    jy, jm, jd = gregorian_to_jalali(tehran.year, tehran.month, tehran.day)
    formatted = f"{jy:04d}/{jm:02d}/{jd:02d} - {tehran.strftime('%H:%M')}"
    return formatted.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


templates.env.globals["format_tehran"] = format_jalali_tehran


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _wallet_balance(session: Session, customer_id: int) -> int:
    total = session.exec(
        select(func.coalesce(func.sum(WalletTransaction.amount), 0)).where(
            WalletTransaction.customer_id == customer_id
        )
    ).one()
    return int(total or 0)


def _money(value: int | None) -> int:
    return int(value or 0)


def hash_password(password: str, salt: bytes | None = None) -> str:
    if salt is None:
        salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"pbkdf2${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if stored.startswith("pbkdf2$"):
        _, salt_hex, digest_hex = stored.split("$")
        salt = bytes.fromhex(salt_hex)
        expected = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
        return hmac.compare_digest(expected.hex(), digest_hex)
    return hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(), stored)


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def get_session(request: Request) -> UserSession | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    with Session(engine) as s:
        return s.exec(
            select(UserSession).where(
                UserSession.token == token,
                UserSession.expires_at > utcnow(),
            )
        ).first()


def get_current_user(request: Request) -> User | None:
    if hasattr(request.state, "current_user"):
        return request.state.current_user
    sess = get_session(request)
    if not sess:
        request.state.current_user = None
        return None
    with Session(engine) as s:
        user = s.get(User, sess.user_id)
        if user and user.is_active and not user.is_deleted:
            request.state.current_user = user
            return user
    request.state.current_user = None
    return None


def _is_api(request: Request) -> bool:
    return request.url.path.startswith("/api/")


def require_user(request: Request) -> User:
    user = get_current_user(request)
    if not user:
        next_url = request.url.path
        if request.url.query:
            next_url += "?" + request.url.query
        if _is_api(request):
            raise HTTPException(401, "نیاز به ورود")
        raise HTTPException(302, headers={"Location": f"/login?next={next_url}"})
    return user


def require_permission(name: str):
    def checker(request: Request) -> User:
        user = require_user(request)
        if not user.has_permission(name):
            if _is_api(request):
                raise HTTPException(403, "دسترسی ندارید")
            raise HTTPException(302, headers={"Location": "/"})
        return user
    return checker


def require_any_permission(*names: str):
    def checker(request: Request) -> User:
        user = require_user(request)
        if not any(user.has_permission(name) for name in names):
            if _is_api(request):
                raise HTTPException(403, "دسترسی ندارید")
            raise HTTPException(302, headers={"Location": "/"})
        return user
    return checker


def _managed_user_or_404(session: Session, manager: User, target_id: int) -> User:
    target = session.get(User, target_id)
    if not target or target.is_deleted or target.role == "owner":
        raise HTTPException(404, "ادمین پیدا نشد")
    if not manager.is_owner() and target.parent_user_id != manager.id:
        # Do not disclose whether an account outside this manager's scope exists
        raise HTTPException(404, "ادمین پیدا نشد")
    return target


def _submitted_permissions(form, manager: User) -> dict[str, bool]:
    allowed = set(PERMISSION_KEYS) if manager.is_owner() else {
        key for key in PERMISSION_KEYS if manager.has_permission(key)
    }
    submitted = {key for key in PERMISSION_KEYS if form.get(key) == "on"}
    forbidden = submitted - allowed
    if forbidden:
        raise HTTPException(403, "امکان واگذاری دسترسی‌ای که خودتان ندارید وجود ندارد")
    return {key: key in submitted for key in PERMISSION_KEYS}


def _sync_legacy_permission_columns(target: User, permissions: dict[str, bool]) -> None:
    target.can_quick_sale = permissions.get("quick_sale", False)
    target.can_full_sale = permissions.get("full_sale", False)
    target.can_search = permissions.get("search", False)
    target.can_view_reports = permissions.get("view_reports", False)
    target.can_view_sales = permissions.get("view_sales", False)
    target.can_manage_columns = permissions.get("add_column", False) or permissions.get("delete_column", False)
    target.can_manage_products = any(permissions.get(key, False) for key in (
        "view_products", "create_product", "edit_product", "delete_product",
        "view_low_stock", "manage_stock_alerts", "view_stock_history", "bulk_price_update",
        "view_suppliers", "create_supplier", "edit_supplier", "deactivate_supplier",
        "view_stock_entries", "create_stock_entry", "edit_stock_entry",
        "delete_stock_entry", "restore_stock_entry",
    ))
    target.can_view_current_columns = permissions.get("view_current_columns", False)
    target.can_view_purchase_cost = permissions.get("view_purchase_cost", False)


def _permission_groups_for_manager(manager: User):
    groups = []
    for group_name, entries in PERMISSION_GROUPS:
        allowed_entries = [entry for entry in entries
                           if manager.is_owner() or manager.has_permission(entry[0])]
        if allowed_entries:
            groups.append((group_name, allowed_entries))
    return groups


def _deactivate_descendant_tree(session: Session, parent_id: int) -> None:
    children = session.exec(
        select(User).where(User.parent_user_id == parent_id, User.is_deleted == False)
    ).all()
    for child in children:
        child.is_active = False
        session.add(child)
        for sess in session.exec(select(UserSession).where(UserSession.user_id == child.id)).all():
            session.delete(sess)
        _deactivate_descendant_tree(session, child.id)


def _prune_descendant_permissions(session: Session, parent: User) -> None:
    """Keep every child/grandchild permission within its live parent's grants"""
    children = session.exec(
        select(User).where(User.parent_user_id == parent.id, User.is_deleted == False)
    ).all()
    for child in children:
        prior = child.permission_map()
        effective = {}
        for key in PERMISSION_KEYS:
            child_had = bool(prior[key]) if key in prior else child.has_permission(key)
            effective[key] = child_had and parent.has_permission(key)
        child.permissions_json = json.dumps(effective, ensure_ascii=False, sort_keys=True)
        _sync_legacy_permission_columns(child, effective)
        session.add(child)
        _prune_descendant_permissions(session, child)


def require_owner(request: Request) -> User:
    user = require_user(request)
    if not user.is_owner():
        if _is_api(request):
            raise HTTPException(403, "فقط مالک")
        raise HTTPException(302, headers={"Location": "/"})
    return user


def verify_csrf(request: Request, form_token: str) -> None:
    sess = get_session(request)
    if not sess or not form_token or not hmac.compare_digest(sess.csrf_token, form_token):
        raise HTTPException(403, "CSRF validation failed")


def verify_csrf_header(request: Request) -> None:
    sess = get_session(request)
    token = request.headers.get("x-csrf-token", "")
    if not sess or not token or not hmac.compare_digest(sess.csrf_token, token):
        raise HTTPException(403, "CSRF validation failed")


def _safe_next(next_url: str) -> str:
    if not next_url or not next_url.startswith("/"):
        return "/"
    if next_url.startswith("//") or "\\" in next_url:
        return "/"
    return next_url


def _discount_breakdown_html(items, total_discount: int, invoice_discount: int) -> str:
    if not items or not total_discount:
        return ""
    rows = []
    for item in items:
        qty = int(item.quantity or 0)
        unit_discount = int(item.discount_per_unit or 0)
        line_discount = int(getattr(item, "discount_total", 0) or 0)
        invoice_share = int(getattr(item, "invoice_discount_share", 0) or 0)
        line_total = getattr(item, "final_line_total", None)
        if line_total is None:
            line_total = int(item.final_unit_price or 0) * qty - line_discount - invoice_share
        rows.append(
            "<tr><td>{}</td><td>{}</td><td>{:,}</td><td>{:,}</td><td>{:,}</td><td>{:,}</td></tr>".format(
                html_escape(str(item.product_name)), qty, unit_discount, line_discount,
                invoice_share, max(0, int(line_total or 0))
            )
        )
    return ("<section class='card shadow-sm mt-3 shopcrm-discount-breakdown'>"
            "<div class='card-header'>جزئیات تخفیف‌ها</div><div class='card-body'>"
            "<div class='table-responsive'><table class='table table-sm align-middle'><thead><tr>"
            "<th>کالا</th><th>تعداد</th><th>تخفیف هر واحد</th><th>تخفیف کل ردیف</th>"
            "<th>سهم از تخفیف فاکتور</th><th>مبلغ نهایی ردیف</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table></div>"
            + "<div class='small text-body-secondary'>تخفیف کل فاکتور: {:,} تومان · مجموع تخفیف‌ها: {:,} تومان</div>".format(
                int(invoice_discount or 0), int(total_discount or 0)
            ) + "</div></section>")


def render(request: Request, name: str, status_code: int = 200, **ctx):
    user = get_current_user(request)
    sess = get_session(request)
    response = templates.TemplateResponse(name, {
        "request": request,
        "current_user": user,
        "csrf_token": sess.csrf_token if sess else "",
        **ctx,
    }, status_code=status_code)

    additions = []
    path = request.url.path

    if path == "/sales":
        additions.append("""<script>
        (() => {
          const clean = () => document.querySelectorAll('table').forEach(table => {
            if (table.dataset.shopcrmNoItemCol === '1') return;
            const headers = [...table.querySelectorAll('thead tr:last-child th')];
            const index = headers.findIndex(th => {
              const label = (th.innerText || th.textContent || '').trim();
              return label.startsWith('کالا') || label === 'محصول';
            });
            if (index < 0) return;
            const col = index + 1;
            const style = document.createElement('style');
            style.textContent = `table.shopcrm-no-item-col thead th:nth-child(${col}), table.shopcrm-no-item-col tbody td:nth-child(${col}), table.shopcrm-no-item-col tfoot td:nth-child(${col}) { display:none !important; }`;
            document.head.appendChild(style);
            table.classList.add('shopcrm-no-item-col');
            table.dataset.shopcrmNoItemCol = '1';
          });
          clean();
          const observer = new MutationObserver(clean);
          observer.observe(document.body, {childList:true, subtree:true});
          setTimeout(() => observer.disconnect(), 12000);
        })();
        </script>""")

    # جدول جزئیات تخفیف فقط در صفحه مدیریت فاکتور نشان داده می‌شود، نه در صفحه پرینت فاکتور
    if re.fullmatch(r"/sales/\d+", path):
        data = ctx.get("data") or {}
        items = data.get("items") or data.get("values") or []
        sale = data.get("sale")
        invoice_discount = data.get("invoice_discount", getattr(sale, "discount_amount", 0) if sale else 0)
        additions.append(_discount_breakdown_html(items, data.get("total_discount", 0), invoice_discount))

    if additions and response.body:
        body = response.body.decode("utf-8")
        snippet = "\n".join(x for x in additions if x)
        if "</body>" in body:
            body = body.replace("</body>", snippet + "\n</body>", 1)
        else:
            body += snippet
        response.body = body.encode("utf-8")
        response.headers["content-length"] = str(len(response.body))
    return response


# Lifespan

@asynccontextmanager
async def lifespan(app: FastAPI):
    SQLModel.metadata.create_all(engine)
    _migrate_legacy_schema()
    with Session(engine) as session:
        for s in session.exec(select(UserSession).where(UserSession.expires_at < utcnow())).all():
            session.delete(s)

        if not session.exec(select(User)).first():
            session.add(User(
                username="owner",
                password_hash=hash_password("owner"),
                role="owner",
                full_name="مالک",
                is_active=True,
            ))
            print("✅ owner پیش‌فرض: owner / owner")

        if not session.exec(select(StoreSettings)).first():
            session.add(StoreSettings(name="ShopCRM"))

        if not session.exec(select(Column)).first():
            defaults = [
                Column(name="جنسیت خریدار", type="choice", options="مرد,زن",
                       is_default=True, order=0, scope="sale"),
                Column(name="سن حدودی خریدار", type="number",
                       is_default=False, order=1, scope="sale"),
                Column(name="قد حدودی (سانت)", type="number",
                       is_default=False, order=2, scope="sale"),
                Column(name="توضیحات", type="textarea",
                       is_default=False, order=3, scope="sale"),
            ]
            for col in defaults:
                session.add(col)

        # Test Products
        if not session.exec(select(Product)).first():
            seed = [
                ("مداد", 50_000, 50),
                ("دفتر 50 برگ سیمی 80 گرم", 150_000, 200),
                ("خودکار کیان", 35_000, 200),
                ("دفتر 100 برگ سیمی 80 گرم", 255_000, 200),
                ("تراش مخزن دار کرونا", 65_000, 20),
                ("خودکار X3 استایلیش", 49_000, 100),
                ("مداد فشنگی", 80_000, 30),
                ("یدک کلاسور 100 برگ", 290_000, 15),
                ("پاک کن کچل شو", 110_000, 15),
                ("اتود آفیس", 85_000, 20),
                ("اتود اونر", 125_000, 20),
                ("مغز اتود سی کلاس", 80_000, 100),
                ("مغز اتود کرونا", 50_000, 80),
                ("دفتر زبان 50 برگ دو خط فردیس", 130_000, 100),
                ("مقوا رنگی A4 بسته 10 عددی", 150_000, 30),
                ("باتری قلمی", 45_000, 100),
                ("باتری سکه ای 2032", 60_000, 10),
                ("ماژیک وایت برد صدف", 60_000, 50),
            ]
            for name, price, stock_quantity in seed:
                session.add(Product(name=name, price=price, stock_quantity=stock_quantity))

        session.commit()
    yield


app = FastAPI(
    title=CONFIG["app"]["title"],
    lifespan=lifespan
)

app.mount(
    "/static",
    StaticFiles(directory=str(STATIC_DIR)),
    name="static"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Advanced analytics: a separate subsystem keeps query construction and UI
# logic out of the main application module
app.include_router(build_analytics_router(
    engine=engine,
    render=render,
    require_permission=require_permission,
    verify_csrf_header=verify_csrf_header,
))


# Persian numbers

PERSIAN_DIGITS = ["صفر", "یک", "دو", "سه", "چهار", "پنج", "شش", "هفت", "هشت", "نه"]
PERSIAN_TEENS = ["ده", "یازده", "دوازده", "سیزده", "چهارده", "پانزده", "شانزده", "هفده", "هجده", "نوزده"]
PERSIAN_TENS = ["", "", "بیست", "سی", "چهل", "پنجاه", "شصت", "هفتاد", "هشتاد", "نود"]
PERSIAN_HUNDREDS = ["", "صد", "دویست", "سیصد", "چهارصد", "پانصد", "ششصد", "هفتصد", "هشتصد", "نهصد"]
PERSIAN_UNITS = ["", "هزار", "میلیون", "میلیارد", "تریلیون"]


def _below_1000(num: int) -> str:
    if num == 0:
        return ""
    parts = []
    if num >= 100:
        parts.append(PERSIAN_HUNDREDS[num // 100])
        num %= 100
    if 10 <= num < 20:
        parts.append(PERSIAN_TEENS[num - 10])
        num = 0
    elif num >= 20:
        parts.append(PERSIAN_TENS[num // 10])
        num %= 10
        if num > 0:
            parts.append(PERSIAN_DIGITS[num])
            num = 0
    elif num > 0:
        parts.append(PERSIAN_DIGITS[num])
    return " و ".join(parts)


def number_to_persian(n: int) -> str:
    if n == 0:
        return "صفر"
    if n < 0:
        return "منفی " + number_to_persian(-n)
    parts, unit_idx = [], 0
    while n > 0:
        part = n % 1000
        if part > 0:
            chunk = _below_1000(part)
            if unit_idx > 0 and unit_idx < len(PERSIAN_UNITS):
                chunk += " " + PERSIAN_UNITS[unit_idx]
            parts.append(chunk)
        n //= 1000
        unit_idx += 1
    return " و ".join(reversed(parts))


# Helpers

def _get_columns(session, default_only: bool = False, scope: str | None = None):
    q = select(Column).order_by(Column.order.asc())
    if default_only:
        q = q.where(Column.is_default == True)  # type: ignore
    if scope:
        q = q.where(Column.scope == scope)
    return session.exec(q).all()


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


_PERSIAN_ALPHABET = "ا آ ب پ ت ث ج چ ح خ د ذ ر ز ژ س ش ص ض ط ظ ع غ ف ق ک گ ل م ن و ه ی"
_PERSIAN_SORT_ORDER = {char: index for index, char in enumerate(_PERSIAN_ALPHABET.replace(" ", ""))}
_PERSIAN_SEARCH_REPLACEMENTS = (
    ("آ", "ا"), ("ي", "ی"), ("ى", "ی"), ("ئ", "ی"),
    ("ك", "ک"), ("أ", "ا"), ("إ", "ا"), ("ٱ", "ا"),
)
_PERSIAN_CHAR_TRANSLATION = str.maketrans(dict(_PERSIAN_SEARCH_REPLACEMENTS))


def _normalize_product_search(value: str) -> str:
    """Normalize Arabic/Persian character variants for product search"""
    text = unicodedata.normalize("NFKC", str(value or "")).translate(_PERSIAN_CHAR_TRANSLATION).casefold()
    normalized = []
    for char in text:
        if char == "ـ" or char in {"\u200c", "\u200d", "\u2060", "\ufeff"}:
            continue
        if unicodedata.category(char) == "Mn":
            continue
        normalized.append(char)
    return "".join(normalized).strip()


def _persian_product_sort_key(value: str) -> tuple[int, ...]:
    """Return a stable Persian-alphabet sort key (with other chars after Persian)."""
    normalized = _normalize_product_search(value)
    return tuple(
        _PERSIAN_SORT_ORDER[char] if char in _PERSIAN_SORT_ORDER else 1000 + ord(char)
        for char in normalized
    )


def _normalized_product_name_sql():
    """SQLite expression mirroring the important character normalization rules."""
    expression = Product.name
    for source, target in _PERSIAN_SEARCH_REPLACEMENTS:
        expression = func.replace(expression, source, target)
    removable = ["ـ", "\u200c", "\u200d", "\u2060", "\ufeff"]
    removable.extend(chr(codepoint) for codepoint in range(0x064B, 0x0660))
    removable.extend(["\u0670"])
    removable.extend(chr(codepoint) for codepoint in range(0x06D6, 0x06EE))
    for character in removable:
        expression = func.replace(expression, character, "")
    return expression


def _read_category_ids(form) -> list[int]:
    """Read and validate repeated category_ids form fields"""
    raw_ids = form.getlist("category_ids") if hasattr(form, "getlist") else []
    ids: list[int] = []
    for raw in raw_ids:
        value = str(raw or "").strip()
        if not value:
            continue
        try:
            category_id = int(value)
        except ValueError as exc:
            raise HTTPException(400, "شناسه دسته‌بندی نامعتبر است") from exc
        if category_id not in ids:
            ids.append(category_id)
    return ids


def _validate_category_ids(session: Session, category_ids: list[int]) -> None:
    if not category_ids:
        return
    found = session.exec(select(Category.id).where(Category.id.in_(category_ids))).all()
    if len(found) != len(category_ids):
        raise HTTPException(400, "یک یا چند دسته‌بندی انتخاب‌شده وجود ندارد")


def _replace_product_categories(session: Session, product_id: int, category_ids: list[int]) -> None:
    existing = session.exec(
        select(ProductCategoryLink).where(ProductCategoryLink.product_id == product_id)
    ).all()
    existing_by_category = {link.category_id: link for link in existing}
    requested_ids = set(category_ids)

    for category_id, link in existing_by_category.items():
        if category_id not in requested_ids:
            session.delete(link)

    for category_id in sorted(requested_ids - set(existing_by_category)):
        session.add(ProductCategoryLink(product_id=product_id, category_id=category_id))


_BULK_NUMERIC_FIELDS = {"price", "purchase_price", "stock_quantity"}
_BULK_MAX_GROUPS = 20
_BULK_MAX_CONDITIONS = 60
_BULK_MAX_PRICE = 9_000_000_000_000_000


def _bulk_decimal(raw, label: str) -> Decimal:
    text = str(raw if raw is not None else "").strip()
    digit_map = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    text = text.translate(digit_map).replace("٬", "").replace(",", "").replace("٫", ".")
    text = "".join(text.split())
    if not text:
        raise HTTPException(400, f"{label} را وارد کنید")
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise HTTPException(400, f"{label} نامعتبر است") from exc
    if not value.is_finite():
        raise HTTPException(400, f"{label} نامعتبر است")
    return value


def _bulk_normalize_filter(raw_filter, session: Session, user: User) -> dict:
    if not isinstance(raw_filter, dict):
        raise HTTPException(400, "ساختار فیلترها نامعتبر است")

    root_logic = str(raw_filter.get("logic", "and")).lower()
    if root_logic not in {"and", "or"}:
        raise HTTPException(400, "ترکیب گروه‌های فیلتر نامعتبر است")

    raw_groups = raw_filter.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups or len(raw_groups) > _BULK_MAX_GROUPS:
        raise HTTPException(400, "حداقل یک گروه فیلتر لازم است و حداکثر ۲۰ گروه مجاز است")

    groups: list[dict] = []
    total_conditions = 0
    referenced_categories: set[int] = set()

    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            raise HTTPException(400, "یکی از گروه‌های فیلتر نامعتبر است")
        group_logic = str(raw_group.get("logic", "and")).lower()
        if group_logic not in {"and", "or"}:
            raise HTTPException(400, "ترکیب شرط‌های یک گروه نامعتبر است")
        raw_conditions = raw_group.get("conditions")
        if not isinstance(raw_conditions, list) or not raw_conditions:
            raise HTTPException(400, "هر گروه باید حداقل یک شرط داشته باشد")

        conditions: list[dict] = []
        for raw_condition in raw_conditions:
            total_conditions += 1
            if total_conditions > _BULK_MAX_CONDITIONS:
                raise HTTPException(400, "حداکثر ۶۰ شرط فیلتر مجاز است")
            if not isinstance(raw_condition, dict):
                raise HTTPException(400, "یکی از شرط‌های فیلتر نامعتبر است")

            field = str(raw_condition.get("field", "")).strip()
            operator = str(raw_condition.get("operator", "")).strip().lower()
            value = raw_condition.get("value")

            if field == "name":
                if operator not in {"contains", "not_contains", "starts_with", "equals"}:
                    raise HTTPException(400, "عملگر فیلتر نام کالا نامعتبر است")
                text_value = _normalize_product_search(str(value or ""))
                if not text_value or len(text_value) > 120:
                    raise HTTPException(400, "متن جستجوی نام کالا باید بین ۱ تا ۱۲۰ نویسه باشد")
                conditions.append({"field": field, "operator": operator, "value": text_value})

            elif field == "category":
                if operator == "uncategorized":
                    conditions.append({"field": field, "operator": operator, "value": []})
                    continue
                if operator not in {"any_of", "all_of", "none_of"}:
                    raise HTTPException(400, "عملگر فیلتر دسته‌بندی نامعتبر است")
                if not isinstance(value, list) or not value or len(value) > 50:
                    raise HTTPException(400, "برای فیلتر دسته‌بندی، حداقل یک دسته انتخاب کنید")
                category_ids = []
                for raw_id in value:
                    try:
                        category_id = int(raw_id)
                    except (TypeError, ValueError) as exc:
                        raise HTTPException(400, "شناسه دسته‌بندی نامعتبر است") from exc
                    if category_id <= 0:
                        raise HTTPException(400, "شناسه دسته‌بندی نامعتبر است")
                    if category_id not in category_ids:
                        category_ids.append(category_id)
                referenced_categories.update(category_ids)
                conditions.append({"field": field, "operator": operator,
                                   "value": sorted(category_ids)})

            elif field in _BULK_NUMERIC_FIELDS:
                if field == "purchase_price" and not user.has_permission("view_purchase_cost"):
                    raise HTTPException(403, "برای فیلتر قیمت خرید دسترسی لازم را ندارید")
                if operator not in {"eq", "gt", "gte", "lt", "lte", "between"}:
                    raise HTTPException(400, "عملگر فیلتر عددی نامعتبر است")
                if operator == "between":
                    if not isinstance(value, list) or len(value) != 2:
                        raise HTTPException(400, "برای بازه، حداقل و حداکثر را وارد کنید")
                    low = _bulk_decimal(value[0], "حداقل بازه")
                    high = _bulk_decimal(value[1], "حداکثر بازه")
                    if low < 0 or high < low or low != low.to_integral_value() or high != high.to_integral_value():
                        raise HTTPException(400, "بازه باید شامل اعداد صحیح و نامنفی باشد")
                    normalized_value = [str(int(low)), str(int(high))]
                else:
                    number = _bulk_decimal(value, "مقدار فیلتر")
                    if number < 0 or number != number.to_integral_value():
                        raise HTTPException(400, "مقدار فیلتر باید عدد صحیح و نامنفی باشد")
                    normalized_value = str(int(number))
                conditions.append({"field": field, "operator": operator,
                                   "value": normalized_value})

            elif field == "status":
                if operator not in {"is", "is_not"} or not isinstance(value, str) or value not in {"active", "inactive"}:
                    raise HTTPException(400, "فیلتر وضعیت محصول نامعتبر است")
                conditions.append({"field": field, "operator": operator, "value": value})

            else:
                raise HTTPException(400, "نوع یکی از فیلترها پشتیبانی نمی‌شود")

        groups.append({"logic": group_logic, "conditions": conditions})

    if referenced_categories:
        _validate_category_ids(session, sorted(referenced_categories))

    return {"logic": root_logic, "groups": groups}


def _bulk_build_filter_expression(normalized_filter: dict):
    group_expressions = []
    for group in normalized_filter["groups"]:
        condition_expressions = []
        for condition in group["conditions"]:
            field = condition["field"]
            operator = condition["operator"]
            value = condition["value"]

            if field == "name":
                name_expr = _normalized_product_name_sql()
                if operator == "contains":
                    condition_expr = name_expr.like(f"%{_escape_like(value)}%", escape="\\")
                elif operator == "not_contains":
                    condition_expr = ~name_expr.like(f"%{_escape_like(value)}%", escape="\\")
                elif operator == "starts_with":
                    condition_expr = name_expr.like(f"{_escape_like(value)}%", escape="\\")
                else:
                    condition_expr = func.lower(name_expr) == value

            elif field == "category":
                if operator == "uncategorized":
                    condition_expr = ~exists(
                        select(ProductCategoryLink.id).where(
                            ProductCategoryLink.product_id == Product.id
                        )
                    )
                else:
                    category_ids = value
                    matching_links = select(ProductCategoryLink.id).where(
                        ProductCategoryLink.product_id == Product.id,
                        ProductCategoryLink.category_id.in_(category_ids),
                    )
                    if operator == "any_of":
                        condition_expr = exists(matching_links)
                    elif operator == "none_of":
                        condition_expr = ~exists(matching_links)
                    else:
                        category_count = select(
                            func.count(func.distinct(ProductCategoryLink.category_id))
                        ).where(
                            ProductCategoryLink.product_id == Product.id,
                            ProductCategoryLink.category_id.in_(category_ids),
                        ).scalar_subquery()
                        condition_expr = category_count == len(category_ids)

            elif field in _BULK_NUMERIC_FIELDS:
                column = getattr(Product, field)
                if operator == "between":
                    condition_expr = column.between(int(value[0]), int(value[1]))
                else:
                    number = int(value)
                    operator_map = {
                        "eq": column == number,
                        "gt": column > number,
                        "gte": column >= number,
                        "lt": column < number,
                        "lte": column <= number,
                    }
                    condition_expr = operator_map[operator]

            else:  # status
                active = value == "active"
                condition_expr = (Product.is_active == active)
                if operator == "is_not":
                    condition_expr = ~condition_expr

            condition_expressions.append(condition_expr)

        group_expressions.append(
            and_(*condition_expressions) if group["logic"] == "and"
            else or_(*condition_expressions)
        )

    return (and_(*group_expressions) if normalized_filter["logic"] == "and"
            else or_(*group_expressions))


def _bulk_parse_adjustment(data: dict, user: User) -> dict:
    target_field = str(data.get("target_field", "price"))
    if target_field not in {"price", "purchase_price"}:
        raise HTTPException(400, "نوع قیمت انتخاب‌شده نامعتبر است")
    if target_field == "purchase_price" and not user.has_permission("view_purchase_cost"):
        raise HTTPException(403, "برای تغییر قیمت خرید دسترسی لازم را ندارید")

    change_type = str(data.get("change_type", "amount"))
    direction = str(data.get("direction", "increase"))
    if change_type not in {"amount", "percent"}:
        raise HTTPException(400, "نوع تغییر قیمت نامعتبر است")
    if direction not in {"increase", "decrease"}:
        raise HTTPException(400, "جهت تغییر قیمت نامعتبر است")

    value = _bulk_decimal(data.get("value"), "مقدار تغییر قیمت")
    if value <= 0:
        raise HTTPException(400, "مقدار تغییر قیمت باید بیشتر از صفر باشد")
    if change_type == "amount":
        if value != value.to_integral_value() or value > _BULK_MAX_PRICE:
            raise HTTPException(400, "تغییر مقداری باید یک عدد صحیح و معتبر باشد")
    else:
        if value > 10000 or (direction == "decrease" and value > 100):
            raise HTTPException(400, "درصد واردشده خارج از محدوده مجاز است")
        if value.as_tuple().exponent < -2:
            raise HTTPException(400, "درصد حداکثر می‌تواند دو رقم اعشار داشته باشد")

    normalized_value = format(value.normalize(), "f")
    return {
        "target_field": target_field,
        "change_type": change_type,
        "direction": direction,
        "value": normalized_value,
    }


def _bulk_calculate_new_price(old_value: int, adjustment: dict) -> int:
    value = Decimal(adjustment["value"])
    if adjustment["change_type"] == "amount":
        amount = int(value)
        new_value = old_value + amount if adjustment["direction"] == "increase" else old_value - amount
    else:
        ratio = value / Decimal(100)
        multiplier = Decimal(1) + ratio if adjustment["direction"] == "increase" else Decimal(1) - ratio
        new_value = int((Decimal(old_value) * multiplier).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    if new_value < 0:
        raise ValueError("negative price")
    if new_value > _BULK_MAX_PRICE:
        raise ValueError("price overflow")
    return new_value


def _bulk_collect_rows(session: Session, normalized_filter: dict, adjustment: dict) -> list[dict]:
    target_field = adjustment["target_field"]
    target_column = getattr(Product, target_field)
    filter_expression = _bulk_build_filter_expression(normalized_filter)
    products = session.exec(
        select(Product).where(filter_expression, target_column.is_not(None)).order_by(Product.id)
    ).all()

    rows = []
    invalid_names = []
    for product in products:
        old_value = int(getattr(product, target_field))
        try:
            new_value = _bulk_calculate_new_price(old_value, adjustment)
        except ValueError:
            if len(invalid_names) < 5:
                invalid_names.append(product.name)
            continue
        if new_value == old_value:
            continue
        rows.append({"product_id": product.id, "name": product.name,
                     "old_value": old_value, "new_value": new_value,
                     "is_active": bool(product.is_active)})

    if invalid_names:
        joined = "، ".join(invalid_names)
        raise HTTPException(
            400,
            f"تغییر انتخاب‌شده برای بعضی کالاها قیمت منفی یا خارج از محدوده ایجاد می‌کند؛ عملیات انجام نشد. نمونه: {joined}",
        )
    return rows


def _bulk_preview_signature(request: Request, normalized_filter: dict,
                            adjustment: dict, rows: list[dict]) -> str:
    session = get_session(request)
    if not session:
        raise HTTPException(403, "نشست کاربری معتبر نیست؛ دوباره وارد شوید")
    signature_data = {
        "user_id": request.state.current_user.id,
        "filter": normalized_filter,
        "adjustment": adjustment,
        "rows": [[row["product_id"], row["name"], row["is_active"],
                   row["old_value"], row["new_value"]] for row in rows],
    }
    serialized = json.dumps(signature_data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hmac.new(session.csrf_token.encode("utf-8"), serialized.encode("utf-8"), hashlib.sha256).hexdigest()


def _to_int(v):
    try:
        return int(float(str(v)))
    except (ValueError, TypeError):
        return None


def _parse_in_values(value):
    """Convert an IN filter value into a clean list of exact-match values"""
    if isinstance(value, (list, tuple, set)):
        raw_values = list(value)
    else:
        text = str(value or "").strip()
        if not text:
            return []
        # Also accept a JSON array when a client sends one
        if text.startswith("[") and text.endswith("]"):
            try:
                decoded = json.loads(text)
                if isinstance(decoded, list):
                    raw_values = decoded
                else:
                    raw_values = [text]
            except (json.JSONDecodeError, TypeError):
                raw_values = re.split(r"[,،;\n\r]+", text)
        else:
            raw_values = re.split(r"[,،;\n\r]+", text)

    cleaned = []
    for item in raw_values:
        item = str(item).strip().strip('\"\'')
        if item and item not in cleaned:
            cleaned.append(item)
    return cleaned


# Auth routes

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "", error: str = ""):
    user = get_current_user(request)
    safe_next = _safe_next(next)
    if user:
        return RedirectResponse(safe_next, status_code=303)
    return render(request, "login.html", error=error, next=safe_next)


@app.post("/login")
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


@app.get("/logout")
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


@app.get("/me/password", response_class=HTMLResponse)
def me_password_page(request: Request, user: User = Depends(require_user), msg: str = "", err: str = ""):
    return render(request, "me_password.html", msg=msg, err=err)


@app.post("/me/password")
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


# Dashboard

@app.get("/", response_class=HTMLResponse)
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


# Sale forms

@app.get("/quick", response_class=HTMLResponse)
def quick_form(request: Request, user: User = Depends(require_permission("quick_sale"))):
    with Session(engine) as s:
        sale_cols = _get_columns(s, default_only=True, scope="sale")
        item_cols = _get_columns(s, scope="item")
    return render(request, "quick.html",
                  form_kind="quick", sale_columns=sale_cols, item_columns=item_cols)


@app.get("/full", response_class=HTMLResponse)
def full_form(request: Request, user: User = Depends(require_permission("full_sale"))):
    with Session(engine) as s:
        sale_cols = _get_columns(s, scope="sale")
        item_cols = _get_columns(s, scope="item")
    return render(request, "full.html",
                  form_kind="full", sale_columns=sale_cols, item_columns=item_cols)


@app.get("/search", response_class=HTMLResponse)
def search_page(request: Request, user: User = Depends(require_permission("search"))):
    return render(request, "search.html")


@app.get("/product-search", response_class=HTMLResponse)
def product_search_page(request: Request, user: User = Depends(require_permission("search"))):
    return render(request, "simple_search.html")


@app.get("/shortcuts", response_class=HTMLResponse)
def shortcuts_page(request: Request, user: User = Depends(require_user)):
    return render(request, "shortcuts.html")


# Customers and wallet

@app.get("/customers", response_class=HTMLResponse)
def customers_page(request: Request, user: User = Depends(require_any_permission("view_customers", "create_customer"))):
    with Session(engine) as s:
        customers = (s.exec(select(Customer).order_by(Customer.full_name, Customer.id)).all()
                     if user.has_permission("view_customers") else [])
        balances = {customer.id: _wallet_balance(s, customer.id) for customer in customers}
    return render(request, "customers.html", customers=customers, balances=balances,
                  can_view_customers=user.has_permission("view_customers"))


@app.get("/customers/{customer_id}", response_class=HTMLResponse)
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


@app.get("/api/customers/options")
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


@app.post("/api/customers/create")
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


@app.post("/api/customers/{customer_id}/update")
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


@app.post("/api/customers/{customer_id}/topup")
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


@app.get("/wallet/returns", response_class=HTMLResponse)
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


@app.post("/api/owner/wallet-returns/{return_id}/approve")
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


# Suppliers and stock entries (purchases)

_STOCK_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _stock_entry_int(raw, label: str, *, optional: bool = False) -> int | None:
    text = str(raw if raw is not None else "").translate(_STOCK_DIGITS)
    text = text.replace("٬", "").replace(",", "").replace(" ", "").strip()
    if not text and optional:
        return None
    if not text:
        raise HTTPException(400, f"{label} را وارد کنید")
    try:
        value = int(text)
    except ValueError as exc:
        raise HTTPException(400, f"{label} نامعتبر است") from exc
    if value < 0:
        raise HTTPException(400, f"{label} نمی‌تواند منفی باشد")
    return value


def _parse_tehran_datetime(raw, label: str, *, optional: bool = False) -> datetime | None:
    text = str(raw or "").strip()
    if not text and optional:
        return None
    if not text:
        raise HTTPException(400, f"{label} را مشخص کنید")
    try:
        value = datetime.fromisoformat(text.translate(_STOCK_DIGITS))
    except ValueError as exc:
        raise HTTPException(400, f"{label} نامعتبر است") from exc
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("Asia/Tehran"))
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _tehran_datetime_input(value: datetime | None) -> str:
    value = value or utcnow()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%dT%H:%M")


def _stock_entry_snapshot(session: Session, entry: StockEntry) -> dict:
    items = session.exec(
        select(StockEntryItem).where(StockEntryItem.stock_entry_id == entry.id)
        .order_by(StockEntryItem.id)
    ).all()
    return {
        "supplier_id": entry.supplier_id,
        "supplier_name": entry.supplier_name,
        "invoice_number": entry.invoice_number,
        "purchase_date": entry.purchase_date.isoformat() if entry.purchase_date else None,
        "received_at": entry.received_at.isoformat() if entry.received_at else None,
        "notes": entry.notes,
        "is_deleted": entry.is_deleted,
        "items": [
            {
                "product_id": item.product_id,
                "product_name": item.product_name,
                "quantity": item.quantity,
                "unit_purchase_price": item.unit_purchase_price,
                "unit_sale_price": item.unit_sale_price,
                "previous_purchase_price": item.previous_purchase_price,
                "previous_sale_price": item.previous_sale_price,
                "purchase_price_applied": item.purchase_price_applied,
                "sale_price_applied": item.sale_price_applied,
            }
            for item in items
        ],
    }


def _stock_entry_history(session: Session, entry: StockEntry, action: str,
                         user: User, snapshot: dict | None = None) -> None:
    session.add(StockEntryHistory(
        stock_entry_id=entry.id,
        action=action,
        snapshot_json=json.dumps(snapshot or _stock_entry_snapshot(session, entry), ensure_ascii=False),
        changed_by_id=user.id,
    ))


def _record_stock_price_history(session: Session, product: Product,
                                old_sale: int | None, old_purchase: int | None,
                                user: User) -> None:
    if old_sale != product.price or old_purchase != product.purchase_price:
        session.add(ProductPriceHistory(
            product_id=product.id,
            old_price=old_sale,
            new_price=product.price,
            old_purchase_price=old_purchase,
            new_purchase_price=product.purchase_price,
            changed_by_id=user.id,
        ))
        product.updated_at = utcnow()
        product.updated_by_id = user.id
        session.add(product)


def _rollback_stock_item_prices(session: Session, item: StockEntryItem,
                                product: Product, user: User) -> None:
    old_sale, old_purchase = product.price, product.purchase_price
    if item.sale_price_applied:
        if product.price == item.unit_sale_price:
            product.price = item.previous_sale_price
        else:
            item.sale_price_applied = False
    if item.purchase_price_applied:
        if product.purchase_price == item.unit_purchase_price:
            product.purchase_price = item.previous_purchase_price
        else:
            item.purchase_price_applied = False
    _record_stock_price_history(session, product, old_sale, old_purchase, user)
    session.add(item)


def _stock_entry_form_lines(form, session: Session,
                            allowed_inactive_product_ids: set[int] | None = None) -> list[dict]:
    product_ids = form.getlist("product_id")
    quantities = form.getlist("quantity")
    purchase_prices = form.getlist("unit_purchase_price")
    sale_prices = form.getlist("unit_sale_price")
    if not product_ids or not (len(product_ids) == len(quantities) == len(purchase_prices) == len(sale_prices)):
        raise HTTPException(400, "حداقل یک محصول کامل برای ورود به انبار ثبت کنید")
    result = []
    seen = set()
    allowed_inactive_product_ids = allowed_inactive_product_ids or set()
    for raw_pid, raw_qty, raw_purchase, raw_sale in zip(product_ids, quantities, purchase_prices, sale_prices):
        pid = _stock_entry_int(raw_pid, "محصول")
        qty = _stock_entry_int(raw_qty, "تعداد")
        purchase_price = _stock_entry_int(raw_purchase, "قیمت خرید")
        sale_price = _stock_entry_int(raw_sale, "قیمت فروش", optional=True)
        if not pid or not qty or qty <= 0:
            raise HTTPException(400, "محصول و تعداد باید معتبر باشند و تعداد بیشتر از صفر باشد")
        if pid in seen:
            raise HTTPException(400, "هر محصول را فقط یک بار در هر ثبت ورود اضافه کنید")
        seen.add(pid)
        product = session.get(Product, pid)
        if not product or (not product.is_active and pid not in allowed_inactive_product_ids):
            raise HTTPException(400, "یکی از محصولات انتخاب‌شده وجود ندارد یا غیرفعال است")
        result.append({
            "product": product,
            "quantity": qty,
            "unit_purchase_price": purchase_price,
            "unit_sale_price": sale_price,
        })
    return result


def _stock_entry_header(form, session: Session, current_entry: StockEntry | None = None) -> dict:
    supplier_id = _stock_entry_int(form.get("supplier_id"), "تأمین‌کننده")
    supplier = session.get(Supplier, supplier_id) if supplier_id else None
    if not supplier:
        raise HTTPException(400, "تأمین‌کننده انتخاب‌شده پیدا نشد")
    if not supplier.is_active and not (current_entry and current_entry.supplier_id == supplier.id):
        raise HTTPException(400, "تأمین‌کننده غیرفعال است")
    received_at = _parse_tehran_datetime(form.get("received_at"), "تاریخ ورود به انبار")
    purchase_date = _parse_tehran_datetime(form.get("purchase_date"), "تاریخ خرید", optional=True)
    return {
        "supplier_id": supplier.id,
        "supplier_name": supplier.name,
        "invoice_number": str(form.get("invoice_number", "")).strip()[:100] or None,
        "purchase_date": purchase_date,
        "received_at": received_at,
        "notes": str(form.get("notes", "")).strip()[:3000] or None,
    }


def _stock_entry_history_summary(event: StockEntryHistory, can_view_cost: bool = False) -> list[str]:
    try:
        snapshot = json.loads(event.snapshot_json or "{}")
    except (TypeError, ValueError):
        return ["رویداد در تاریخچه ثبت شده است."]
    if event.action == "created":
        return [f"ثبت اولیه شامل {len(snapshot.get('items') or [])} قلم کالا بود."]
    if event.action == "deleted":
        return [f"ورود {len(snapshot.get('items') or [])} قلم کالا حذف و اثر موجودی آن برگشت داده شد."]
    if event.action == "restored":
        before = snapshot.get("before") or {}
        return [f"ورود {len(before.get('items') or [])} قلم کالا بازیابی و موجودی آن دوباره اعمال شد."]
    if event.action != "updated":
        return ["رویداد در تاریخچه ثبت شده است."]

    before, after = snapshot.get("before") or {}, snapshot.get("after") or {}
    changes = []
    for key, label in (("supplier_name", "تأمین‌کننده"), ("invoice_number", "شماره فاکتور"),
                       ("purchase_date", "تاریخ خرید"), ("received_at", "تاریخ ورود"), ("notes", "توضیحات")):
        if before.get(key) != after.get(key):
            changes.append(f"{label} تغییر کرد.")
    old_items = {item.get("product_id"): item for item in before.get("items") or []}
    new_items = {item.get("product_id"): item for item in after.get("items") or []}
    for product_id in sorted(set(old_items) | set(new_items), key=lambda x: (x is None, x)):
        old, new = old_items.get(product_id), new_items.get(product_id)
        label = (new or old or {}).get("product_name") or "محصول"
        if old is None:
            changes.append(f"{label}: به این ثبت اضافه شد.")
        elif new is None:
            changes.append(f"{label}: از این ثبت حذف شد.")
        else:
            if old.get("quantity") != new.get("quantity"):
                changes.append(f"{label}: تعداد از {old.get('quantity')} به {new.get('quantity')} تغییر کرد.")
            if can_view_cost and old.get("unit_purchase_price") != new.get("unit_purchase_price"):
                changes.append(f"{label}: قیمت خرید واحد تغییر کرد.")
            if old.get("unit_sale_price") != new.get("unit_sale_price"):
                changes.append(f"{label}: قیمت فروش واحد تغییر کرد.")
    return changes[:12] or ["اطلاعات ثبت بازبینی و ذخیره شد؛ تغییر محسوسی در اقلام ثبت‌شده وجود نداشت."]


def _has_later_stock_entry(session: Session, product_id: int, entry: StockEntry) -> bool:
    later = session.exec(
        select(StockEntryItem.id)
        .join(StockEntry, StockEntry.id == StockEntryItem.stock_entry_id)
        .where(StockEntryItem.product_id == product_id,
               StockEntry.is_deleted == False,
               or_(StockEntry.created_at > entry.created_at,
                   and_(StockEntry.created_at == entry.created_at, StockEntry.id > entry.id)))
    ).first()
    return later is not None


def _rebase_next_stock_item_prices(session: Session, product_id: int, entry: StockEntry,
    expected_purchase: int | None, new_previous_purchase: int | None,
    expected_sale: int | None, new_previous_sale: int | None,
    *, purchase_enabled: bool, sale_enabled: bool) -> None:
    """Rebase later price snapshots, skipping deleted/non-applying receipts.

A chain can contain several soft-deleted receipts between two active ones.
Updating only the immediately following row would leave the next active
receipt pointing at a deleted price. Walk forward until each price chain
reaches its next active receipt that actually applied that price
    """
    later_rows = session.exec(
        select(StockEntryItem, StockEntry)
        .join(StockEntry, StockEntry.id == StockEntryItem.stock_entry_id)
        .where(StockEntryItem.product_id == product_id,
               or_(StockEntry.created_at > entry.created_at,
                   and_(StockEntry.created_at == entry.created_at, StockEntry.id > entry.id)))
        .order_by(StockEntry.created_at, StockEntry.id, StockEntryItem.id)
    ).all()
    for next_item, next_entry in later_rows:
        changed = False
        if purchase_enabled:
            if next_item.previous_purchase_price != expected_purchase:
                purchase_enabled = False
            else:
                next_item.previous_purchase_price = new_previous_purchase
                changed = True
                if not next_entry.is_deleted and next_item.purchase_price_applied:
                    purchase_enabled = False
        if sale_enabled:
            if next_item.previous_sale_price != expected_sale:
                sale_enabled = False
            else:
                next_item.previous_sale_price = new_previous_sale
                changed = True
                if not next_entry.is_deleted and next_item.sale_price_applied:
                    sale_enabled = False
        if changed:
            session.add(next_item)
        if not purchase_enabled and not sale_enabled:
            break


@app.get("/suppliers", response_class=HTMLResponse)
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


@app.post("/api/suppliers/add")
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


@app.post("/api/suppliers/{supplier_id}/update")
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


@app.post("/api/suppliers/{supplier_id}/toggle-active")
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


@app.get("/stock-entries", response_class=HTMLResponse)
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


@app.get("/stock-entries/new", response_class=HTMLResponse)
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


@app.get("/stock-entries/{entry_id}/edit", response_class=HTMLResponse)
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


@app.post("/api/stock-entry/products/add")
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


@app.post("/api/stock-entries/add")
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


@app.post("/api/stock-entries/{entry_id}/update")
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


@app.post("/api/stock-entries/{entry_id}/delete")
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


@app.post("/api/stock-entries/{entry_id}/restore")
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


@app.get("/stock-entries/{entry_id}", response_class=HTMLResponse)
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


# Admin page

@app.get("/admin", response_class=HTMLResponse)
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


# Low stock alerts

@app.get("/low-stock", response_class=HTMLResponse)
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


@app.post("/api/product/{pid}/ignore-low-stock")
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


@app.post("/api/product/{pid}/unignore-low-stock")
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


@app.post("/api/custom-alert/add")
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


@app.post("/api/custom-alert/{aid}/delete")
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



@app.post("/api/custom-alert/{aid}/unignore")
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


@app.post("/api/custom-alert/{aid}/ignore")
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


# Bulk price update

@app.get("/admin/bulk-price-update", response_class=HTMLResponse)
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


async def _read_bulk_json(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "داده ارسالی معتبر نیست") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "ساختار داده ارسالی نامعتبر است")
    return payload


@app.post("/api/bulk-price/preview")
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


@app.post("/api/bulk-price/apply")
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


@app.post("/api/bulk-price/operations/{operation_id}/rollback")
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


# Reports

@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, user: User = Depends(require_permission("view_reports"))):
    return render(request, "reports.html")


def _reports_snapshot(session: Session) -> dict:
    total_sales = session.exec(select(func.count(Sale.id))).one()
    total_items = session.exec(select(func.count(SaleItem.id))).one() or 0
    unit_discount_sum = session.exec(
        select(func.coalesce(func.sum(SaleItem.discount_per_unit * SaleItem.quantity), 0))
    ).one() or 0
    line_discount_sum = session.exec(
        select(func.coalesce(func.sum(SaleItem.discount_total), 0))
    ).one() or 0
    invoice_discount_sum = session.exec(
        select(func.coalesce(func.sum(Sale.discount_amount), 0))
    ).one() or 0
    discount_sum = int(unit_discount_sum) + int(line_discount_sum) + int(invoice_discount_sum)
    line_revenue = session.exec(
        select(func.coalesce(func.sum(SaleItem.final_unit_price * SaleItem.quantity - SaleItem.discount_total), 0))
    ).one() or 0
    revenue = max(0, int(line_revenue) - int(invoice_discount_sum))

    product_label = func.coalesce(Product.name, SaleItem.product_name)
    product_rows = session.exec(
        select(product_label, func.sum(SaleItem.quantity))
        .select_from(SaleItem)
        .outerjoin(Product, Product.id == SaleItem.product_id)
        .group_by(SaleItem.product_id, product_label)
        .order_by(func.sum(SaleItem.quantity).desc())
        .limit(10)
    ).all()
    products = [{"name": row[0], "count": int(row[1] or 0)} for row in product_rows]

    gender_column = session.exec(
        select(Column).where(Column.type == "choice", Column.scope == "sale")
    ).first()
    genders = []
    if gender_column:
        gender_rows = session.exec(
            select(SaleValue.value, func.count(SaleValue.id))
            .where(SaleValue.column_id == gender_column.id)
            .group_by(SaleValue.value)
        ).all()
        genders = [{"name": row[0], "count": int(row[1] or 0)} for row in gender_rows]

    return {
        "total_sales": int(total_sales or 0),
        "total_items": int(total_items or 0),
        "total_discount": discount_sum,
        "total_revenue": revenue,
        "products": products,
        "genders": genders,
    }


@app.get("/api/reports/data")
def reports_data(request: Request, user: User = Depends(require_permission("view_reports"))):
    with Session(engine) as session:
        return _reports_snapshot(session)


def _reports_export_snapshot(file_format: str) -> Response:
    with Session(engine) as session:
        data = _reports_snapshot(session)
    summary_headers = ["شاخص", "مقدار"]
    summary_rows = [
        ["تعداد فاکتورها", data["total_sales"]],
        ["تعداد اقلام فروخته‌شده", data["total_items"]],
        ["درآمد کل (تومان)", data["total_revenue"]],
        ["تخفیف کل (تومان)", data["total_discount"]],
    ]
    product_headers = ["نام کالا", "تعداد فروش"]
    product_rows = [[item["name"], item["count"]] for item in data["products"]]
    gender_headers = ["مقدار", "تعداد"]
    gender_rows = [[item["name"], item["count"]] for item in data["genders"]]

    if file_format == "xlsx":
        return export_workbook_response([
            ("خلاصه", summary_headers, summary_rows),
            ("کالاهای پرفروش", product_headers, product_rows),
            ("توزیع خریداران", gender_headers, gender_rows),
        ], "reports")

    rows = [["خلاصه", name, value] for name, value in summary_rows]
    rows += [["کالاهای پرفروش", name, value] for name, value in product_rows]
    rows += [["توزیع خریداران", name, value] for name, value in gender_rows]
    return export_response(["بخش", "عنوان", "مقدار"], rows, "reports", "csv")


@app.get("/api/reports/export/{file_format}")
def reports_export(file_format: str, user: User = Depends(require_permission("view_reports"))):
    if file_format not in {"csv", "xlsx"}:
        raise HTTPException(404, "فرمت خروجی پشتیبانی نمی‌شود")
    return _reports_export_snapshot(file_format)


# Sales list & detail

def _enrich_sale(session, sale: Sale) -> dict:
    items = session.exec(select(SaleItem).where(SaleItem.sale_id == sale.id)).all()
    sale_values = session.exec(select(SaleValue).where(SaleValue.sale_id == sale.id)).all()
    creator = session.get(User, sale.created_by_id) if sale.created_by_id else None
    customer = session.get(Customer, sale.customer_id) if getattr(sale, "customer_id", None) else None

    total_qty = sum(it.quantity for it in items)
    item_discount_total = sum((it.discount_per_unit * it.quantity) + int(getattr(it, "discount_total", 0) or 0) for it in items)
    total_final = sum(
        int(it.final_line_total) if getattr(it, "final_line_total", None) is not None
        else (it.final_unit_price * it.quantity - int(getattr(it, "discount_total", 0) or 0) - int(getattr(it, "invoice_discount_share", 0) or 0))
        for it in items
    )
    invoice_discount = int(getattr(sale, "discount_amount", 0) or 0)
    total_discount = item_discount_total + invoice_discount

    return {
        "id": sale.id,
        "created_at": sale.created_at,
        "customer_id": getattr(sale, "customer_id", None),
        # Keep both names: templates may use values; APIs use items
        "items": items,
        "values": items,
        "sale_values": sale_values,
        "creator_username": creator.username if creator else None,
        "customer": customer,
        "cash_paid": getattr(sale, "cash_paid", None),
        "wallet_paid": int(getattr(sale, "wallet_paid", 0) or 0),
        "total_qty": total_qty,
        "total_final": total_final,
        "total_discount": total_discount,
        "invoice_discount": invoice_discount,
    }


@app.get("/sales", response_class=HTMLResponse)
def sales_page(request: Request, user: User = Depends(require_permission("view_sales"))):
    with Session(engine) as s:
        sale_columns = _get_columns(s, scope="sale")
        sales = s.exec(select(Sale).order_by(desc(Sale.id)).limit(100)).all()
        enriched = [_enrich_sale(s, sale) for sale in sales]
    return render(request, "sales.html", sales=enriched, sale_columns=sale_columns)


@app.get("/returns", response_class=HTMLResponse)
def returns_index(request: Request, user: User = Depends(require_any_permission("view_returns", "create_return"))):
    with Session(engine) as s:
        sales = s.exec(select(Sale).order_by(desc(Sale.id)).limit(100)).all()
        rows = []
        for sale in sales:
            items = s.exec(select(SaleItem).where(SaleItem.sale_id == sale.id)).all()
            returned_total = 0
            for item in items:
                val = s.exec(select(func.coalesce(func.sum(SaleReturnItem.quantity), 0))
                             .where(SaleReturnItem.sale_item_id == item.id)).one()
                returned_total += int(val or 0)
            rows.append({
                "id": sale.id,
                "created_at": sale.created_at,
                "items_summary": "، ".join(f"{it.quantity}× {it.product_name}" for it in items),
                "total": max(0, sum(
                    int(it.final_line_total) if getattr(it, "final_line_total", None) is not None
                    else it.final_unit_price * it.quantity - int(getattr(it, "discount_total", 0) or 0) - int(getattr(it, "invoice_discount_share", 0) or 0)
                    for it in items
                )),
                "returned_quantity": returned_total,
            })
    return render(request, "returns.html", sales=rows)


@app.get("/sales/{sale_id}/returns", response_class=HTMLResponse)
def sale_returns_page(sale_id: int, request: Request,
                      user: User = Depends(require_any_permission("view_returns", "create_return"))):
    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")
        settings = s.exec(select(StoreSettings)).first()
        deduction_percent = max(0, min(100, int(settings.return_deduction_percent or 0))) if settings else 15
        items = s.exec(select(SaleItem).where(SaleItem.sale_id == sale_id).order_by(SaleItem.id)).all()
        item_rows = []
        item_by_id = {it.id: it for it in items}
        for item in items:
            returned = s.exec(select(func.coalesce(func.sum(SaleReturnItem.quantity), 0))
                              .where(SaleReturnItem.sale_item_id == item.id)).one()
            returned_qty = int(returned or 0)
            product = s.get(Product, item.product_id) if item.product_id else None
            payable_total = (int(item.final_line_total) if getattr(item, "final_line_total", None) is not None
                             else item.final_unit_price * item.quantity - int(getattr(item, "discount_total", 0) or 0)
                                  - int(getattr(item, "invoice_discount_share", 0) or 0))
            item_rows.append({
                "item": item,
                "returned_qty": returned_qty,
                "remaining_qty": max(0, item.quantity - returned_qty),
                "payable_total": max(0, payable_total),
                "can_restock": bool(product),
            })

        return_rows = []
        previous_returns = s.exec(select(SaleReturn).where(SaleReturn.sale_id == sale_id)
                                  .order_by(desc(SaleReturn.created_at))).all()
        for ret in previous_returns:
            actor = s.get(User, ret.created_by_id) if ret.created_by_id else None
            details = []
            ret_items = s.exec(select(SaleReturnItem).where(SaleReturnItem.return_id == ret.id)).all()
            for ritem in ret_items:
                sale_item = item_by_id.get(ritem.sale_item_id) or s.get(SaleItem, ritem.sale_item_id)
                details.append({
                    "name": sale_item.product_name if sale_item else "قلم حذف‌شده",
                    "quantity": ritem.quantity,
                    "restock_quantity": ritem.restock_quantity,
                    "refund_amount": ritem.refund_amount,
                    "deduction_percent": ritem.deduction_percent,
                })
            return_rows.append({
                "id": ret.id,
                "created_at": ret.created_at,
                "total_refund": ret.total_refund,
                "note": ret.note,
                "refund_method": ret.refund_method,
                "approved_at": ret.approved_at,
                "actor": actor.username if actor else "-",
                "items": details,
            })
    return render(request, "sale_returns.html", sale=sale, item_rows=item_rows,
                  return_rows=return_rows, deduction_percent=deduction_percent,
                  can_create_return=user.has_permission("create_return"))


@app.post("/api/sales/{sale_id}/returns")
async def create_sale_return(sale_id: int, request: Request,
                             user: User = Depends(require_permission("create_return"))):
    verify_csrf_header(request)
    body = await request.json()
    if not body.get("accepted_by_seller"):
        raise HTTPException(400, "ثبت مرجوعی باید توسط فروشنده تأیید شود")
    raw_items = body.get("items") or []
    if not raw_items:
        raise HTTPException(400, "حداقل یک قلم برای مرجوعی انتخاب کنید")

    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")
        settings = s.exec(select(StoreSettings)).first()
        deduction_percent = max(0, min(100, int(settings.return_deduction_percent or 0))) if settings else 15

        prepared = []
        seen_item_ids = set()
        for raw in raw_items:
            try:
                sale_item_id = int(raw.get("sale_item_id"))
                qty = int(raw.get("quantity", 0))
                restock_qty = int(raw.get("restock_quantity", 0))
                refund_amount = int(raw.get("refund_amount", 0))
            except (ValueError, TypeError):
                raise HTTPException(400, "اطلاعات یکی از اقلام مرجوعی نامعتبر است")
            if sale_item_id in seen_item_ids:
                raise HTTPException(400, "یک قلم در درخواست مرجوعی تکرار شده است")
            seen_item_ids.add(sale_item_id)
            if qty < 1 or restock_qty < 0 or restock_qty > qty or refund_amount < 0:
                raise HTTPException(400, "تعداد یا مبلغ مرجوعی نامعتبر است")

            item = s.get(SaleItem, sale_item_id)
            if not item or item.sale_id != sale_id:
                raise HTTPException(400, "قلم انتخاب‌شده متعلق به این فاکتور نیست")
            already_returned = s.exec(select(func.coalesce(func.sum(SaleReturnItem.quantity), 0))
                                      .where(SaleReturnItem.sale_item_id == sale_item_id)).one()
            remaining_qty = item.quantity - int(already_returned or 0)
            if qty > remaining_qty:
                raise HTTPException(400, f"از «{item.product_name}» فقط {max(0, remaining_qty)} عدد باقی مانده که مرجوع نشده است")

            product = s.get(Product, item.product_id) if item.product_id else None
            if restock_qty and not product:
                raise HTTPException(400, f"برای «{item.product_name}» محصول انباری متناظر وجود ندارد")

            line_payable = (int(item.final_line_total) if getattr(item, "final_line_total", None) is not None
                            else int(item.final_unit_price or 0) * item.quantity
                                 - int(getattr(item, "discount_total", 0) or 0)
                                 - int(getattr(item, "invoice_discount_share", 0) or 0))
            already_qty = int(already_returned or 0)
            before_amount = (max(0, line_payable) * already_qty) // max(1, item.quantity)
            after_amount = (max(0, line_payable) * (already_qty + qty)) // max(1, item.quantity)
            returned_basis_amount = max(0, after_amount - before_amount)
            suggested_refund = (returned_basis_amount * (100 - deduction_percent) + 50) // 100
            prepared.append({
                "item": item,
                "product": product,
                "quantity": qty,
                "restock_quantity": restock_qty,
                "suggested_refund_amount": suggested_refund,
                "refund_amount": refund_amount,
            })

        note = str(body.get("note", "")).strip()[:1000] or None
        return_record = SaleReturn(
            sale_id=sale_id,
            total_refund=sum(row["refund_amount"] for row in prepared),
            note=note,
            accepted_by_seller=True,
            created_by_id=user.id,
        )
        s.add(return_record)
        s.flush()

        for row in prepared:
            item = row["item"]
            s.add(SaleReturnItem(
                return_id=return_record.id,
                sale_item_id=item.id,
                quantity=row["quantity"],
                restock_quantity=row["restock_quantity"],
                deduction_percent=deduction_percent,
                suggested_refund_amount=row["suggested_refund_amount"],
                refund_amount=row["refund_amount"],
            ))
            if row["restock_quantity"]:
                product = row["product"]
                s.exec(
                    sa_update(Product).where(Product.id == product.id).values(
                        stock_quantity=Product.stock_quantity + row["restock_quantity"],
                        updated_at=utcnow(), updated_by_id=user.id,
                    ).execution_options(synchronize_session=False)
                )
                s.refresh(product)
                s.add(InventoryMovement(
                    product_id=product.id,
                    quantity_change=row["restock_quantity"],
                    reason="sale_return", reference_type="sale_return",
                    reference_id=return_record.id,
                    note=f"برگشت {row['restock_quantity']} عدد از فاکتور {sale_id}",
                    created_by_id=user.id,
                ))
        s.commit()
        return_id = return_record.id
        total_refund = return_record.total_refund

    write_audit(engine, request, "sale.return", user=user, target_type="sale", target_id=sale_id,
                metadata_json=json.dumps({"return_id": return_id, "total_refund": total_refund,
                                          "items_count": len(prepared)}, ensure_ascii=False))
    return {"ok": True, "return_id": return_id, "total_refund": total_refund,
            "redirect": f"/sales/{sale_id}/returns"}


@app.get("/sales/{sale_id}", response_class=HTMLResponse)
def sale_detail(sale_id: int, request: Request, user: User = Depends(require_any_permission("view_sales", "edit_sale", "view_invoice"))):
    can_edit_sale = user.has_permission("edit_sale")
    if not (can_edit_sale or user.has_permission("view_sales") or user.has_permission("view_invoice")):
        raise HTTPException(403, "دسترسی مشاهده این فاکتور را ندارید")
    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")
        data = _enrich_sale(s, sale)
        sale_columns = _get_columns(s, scope="sale")
        item_columns = _get_columns(s, scope="item")
        cols_by_id = {c.id: c.name for c in sale_columns}
        sale_values_map = {str(v.column_id): v.value for v in data["sale_values"]}
        item_values = {}
        for item in data["items"]:
            values = s.exec(select(SaleItemValue).where(SaleItemValue.item_id == item.id)).all()
            item_values[item.id] = {str(v.column_id): v.value for v in values}
        has_returns = bool(s.exec(select(SaleReturn).where(SaleReturn.sale_id == sale_id)).first())
    return render(request, "sale_detail.html", data=data, cols_by_id=cols_by_id,
                  sale_columns=sale_columns, item_columns=item_columns,
                  item_values=item_values, sale_values_map=sale_values_map,
                  can_edit_sale=can_edit_sale, has_returns=has_returns)

# Invoice / Receipt

@app.get("/invoice/{sale_id}", response_class=HTMLResponse)
def invoice_page(sale_id: int, request: Request,
                 user: User = Depends(require_permission("view_invoice"))):
    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")

        settings = s.exec(select(StoreSettings)).first()
        customer = s.get(Customer, sale.customer_id) if sale.customer_id else None
        items = s.exec(select(SaleItem).where(SaleItem.sale_id == sale_id)).all()
        sale_values = s.exec(select(SaleValue).where(SaleValue.sale_id == sale_id)).all()
        sale_cols = {c.id: c.name for c in _get_columns(s, scope="sale")}

        total_qty = sum(it.quantity for it in items)
        total_final = sum(
            int(it.final_line_total) if getattr(it, "final_line_total", None) is not None
            else it.final_unit_price * it.quantity - int(getattr(it, "discount_total", 0) or 0) - int(getattr(it, "invoice_discount_share", 0) or 0)
            for it in items
        )
        total_discount = sum(it.discount_per_unit * it.quantity + int(getattr(it, "discount_total", 0) or 0) for it in items) + int(getattr(sale, "discount_amount", 0) or 0)
        total_words = number_to_persian(total_final) + " تومان" if total_final else ""

        # فیلدهای محرمانه که نباید روی فاکتور ظاهر شوند
        # فیلدهای محرمانه (جنسیت، سن، قد) نباید روی فاکتور ظاهر شوند
        def is_confidential(name: str) -> bool:
            n = (name or "").strip()
            return any(k in n for k in ("جنسیت", "سن", "قد"))
        extras = [
            {"name": sale_cols.get(v.column_id, "?"), "value": v.value}
            for v in sale_values
            if not is_confidential(sale_cols.get(v.column_id, ""))
        ]

        item_count = len(items)
        # تخفیف‌های واحد و ردیف (بدون تخفیف کل فاکتور)
        line_discounts = sum(
            int(it.discount_per_unit or 0) * int(it.quantity or 0) + int(getattr(it, "discount_total", 0) or 0)
            for it in items
        )
        invoice_discount = int(getattr(sale, "discount_amount", 0) or 0)
        jalali_date = format_jalali_tehran(sale.created_at)
        paper_size = (settings.paper_size if settings and getattr(settings, "paper_size", None) else "A5")

    return render(request, "invoice.html",
                  sale=sale, customer=customer, items=items, extras=extras, settings=settings,
                  total_qty=total_qty, total_final=total_final,
                  cash_paid=getattr(sale, "cash_paid", None), wallet_paid=int(getattr(sale, "wallet_paid", 0) or 0),
                  total_discount=total_discount, total_words=total_words,
                  item_count=item_count, line_discounts=line_discounts,
                  invoice_discount=invoice_discount, jalali_date=jalali_date,
                  paper_size=paper_size)

# Sales query & export

@app.post("/api/sales/query")
async def sales_query(request: Request, user: User = Depends(require_permission("view_sales"))):
    verify_csrf_header(request)
    body = await request.json()
    ids = _query_sale_ids(body)
    with Session(engine) as s:
        result = []
        for sid in ids[:200]:
            sale = s.get(Sale, sid)
            if not sale:
                continue
            data = _enrich_sale(s, sale)
            result.append({
                "sale_id": sale.id,
                "created_at": sale.created_at.isoformat(),
                "items_summary": "، ".join(f"{it.quantity}× {it.product_name}" for it in data["items"]),
                "total_qty": data["total_qty"],
                "total_final": data["total_final"],
                "total_discount": data["total_discount"],
            })
    return result


def _sales_export_dataset(body: dict) -> tuple[list[str], list[list]]:
    ids = _query_sale_ids(body)
    headers = [
        "شماره فاکتور", "تاریخ", "مشتری", "پرداخت نقدی", "پرداخت کیف پول",
        "نام کالا", "تعداد", "قیمت دیتابیس", "قیمت فروش", "تخفیف هر واحد",
        "تخفیف کل ردیف", "سهم تخفیف فاکتور", "مبلغ نهایی ردیف",
    ]
    with Session(engine) as s:
        sale_columns = _get_columns(s, scope="sale")
        item_columns = _get_columns(s, scope="item")
        headers += [f"فاکتور: {column.name}" for column in sale_columns]
        headers += [f"قلم: {column.name}" for column in item_columns]
        rows: list[list] = []
        for sale_id in ids:
            sale = s.get(Sale, sale_id)
            if not sale:
                continue
            customer = s.get(Customer, sale.customer_id) if sale.customer_id else None
            items = s.exec(select(SaleItem).where(SaleItem.sale_id == sale_id).order_by(SaleItem.id)).all()
            sale_values = {
                value.column_id: value.value
                for value in s.exec(select(SaleValue).where(SaleValue.sale_id == sale_id)).all()
            }
            if not items:
                items = [None]
            for index, item in enumerate(items):
                item_values = {}
                if item is not None:
                    item_values = {
                        value.column_id: value.value
                        for value in s.exec(select(SaleItemValue).where(SaleItemValue.item_id == item.id)).all()
                    }
                row = [
                    sale.id,
                    sale.created_at,
                    customer.full_name if customer else "",
                    sale.cash_paid,
                    int(getattr(sale, "wallet_paid", 0) or 0),
                    item.product_name if item else "",
                    item.quantity if item else None,
                    item.db_unit_price if item else None,
                    item.manual_unit_price if item else None,
                    item.discount_per_unit if item else None,
                    int(getattr(item, "discount_total", 0) or 0) if item else None,
                    int(getattr(item, "invoice_discount_share", 0) or 0) if item else (int(sale.discount_amount or 0) if index == 0 else 0),
                    (int(item.final_line_total) if getattr(item, "final_line_total", None) is not None else
                     item.final_unit_price * item.quantity - int(getattr(item, "discount_total", 0) or 0) - int(getattr(item, "invoice_discount_share", 0) or 0)) if item else None,
                ]
                row += [sale_values.get(column.id, "") for column in sale_columns]
                row += [item_values.get(column.id, "") for column in item_columns]
                rows.append(row)
    return headers, rows


@app.post("/api/sales/export.csv")
async def sales_export_csv(request: Request, user: User = Depends(require_permission("export_sales"))):
    verify_csrf_header(request)
    body = await request.json()
    headers, rows = _sales_export_dataset(body)
    return export_response(headers, rows, "sales", "csv", sheet_name="فروش‌ها")


@app.post("/api/sales/export.xlsx")
async def sales_export_xlsx(request: Request, user: User = Depends(require_permission("export_sales"))):
    verify_csrf_header(request)
    body = await request.json()
    headers, rows = _sales_export_dataset(body)
    return export_response(headers, rows, "sales", "xlsx", sheet_name="فروش‌ها")


def _parse_iso_date(s: str):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None


def _query_sale_ids(body: dict) -> list[int]:
    from_date = _parse_iso_date(body.get("from_date", ""))
    to_date = _parse_iso_date(body.get("to_date", ""))
    filters = body.get("filters") or []

    with Session(engine) as s:
        stmt = select(Sale.id)
        if from_date:
            stmt = stmt.where(Sale.created_at >= from_date)
        if to_date:
            stmt = stmt.where(Sale.created_at < to_date + timedelta(days=1))
        result: set[int] = set(s.exec(stmt).all())

        for i, f in enumerate(filters):
            colId = f.get("colId")
            op = f.get("op", "=")
            val = str(f.get("value", ""))
            logic = (f.get("logic") or "AND").upper() if i > 0 else "AND"

            ids: set[int] = set()

            if isinstance(colId, str) and colId.startswith("item:"):
                field = colId.split(":", 1)[1]
                if field not in ITEM_FIELDS:
                    continue
                field_obj = getattr(SaleItem, field)
                vstmt = select(SaleItem.sale_id)
                if op == "=":
                    if field == "product_name":
                        vstmt = vstmt.where(field_obj == val)
                    else:
                        n = _to_int(val)
                        if n is not None:
                            vstmt = vstmt.where(field_obj == n)
                elif op == "IN":
                    values = _parse_in_values(f.get("value", ""))
                    if field == "product_name":
                        vstmt = vstmt.where(field_obj.in_(values))
                    else:
                        numeric_values = [_to_int(item) for item in values]
                        numeric_values = [item for item in numeric_values if item is not None]
                        vstmt = vstmt.where(field_obj.in_(numeric_values))
                elif op == "like":
                    if field == "product_name":
                        vstmt = vstmt.where(field_obj.like(f"%{_escape_like(val)}%", escape="\\"))
                    else:
                        continue
                elif op in (">", "<", ">=", "<="):
                    if field == "product_name":
                        continue
                    try:
                        num = float(val)
                    except ValueError:
                        continue
                    col_num = cast(field_obj, Float)
                    vstmt = vstmt.where({
                        ">": col_num > num, "<": col_num < num,
                        ">=": col_num >= num, "<=": col_num <= num,
                    }[op])
                ids = set(s.exec(vstmt).all())
            else:
                try:
                    cid = int(colId)
                except (ValueError, TypeError):
                    continue
                vstmt = select(SaleValue.sale_id).where(SaleValue.column_id == cid)
                if op == "=":
                    vstmt = vstmt.where(SaleValue.value == val)
                elif op == "IN":
                    values = _parse_in_values(f.get("value", ""))
                    vstmt = vstmt.where(SaleValue.value.in_(values))
                elif op == "like":
                    vstmt = vstmt.where(SaleValue.value.like(f"%{_escape_like(val)}%", escape="\\"))
                elif op in (">", "<", ">=", "<="):
                    try:
                        num = float(val)
                    except ValueError:
                        continue
                    col_as_num = cast(SaleValue.value, Float)
                    vstmt = vstmt.where({
                        ">": col_as_num > num, "<": col_as_num < num,
                        ">=": col_as_num >= num, "<=": col_as_num <= num,
                    }[op])
                ids = set(s.exec(vstmt).all())

            if logic == "OR":
                result |= ids
            elif logic == "NOT":
                result -= ids
            else:
                result &= ids

            if not result:
                break

        return sorted(result, reverse=True)


# API: price words

@app.get("/api/price-to-words")
def price_to_words(price: str = "", user: User = Depends(require_any_permission("quick_sale", "full_sale"))):
    try:
        p = int(price)
    except (ValueError, TypeError):
        return {"words": ""}
    return {"words": number_to_persian(p) + " تومان"}


# API: products search (by price)

def _find_products_by_name(session: Session, query: str) -> list[Product]:
    normalized_query = _normalize_product_search(query)
    stmt = select(Product).where(Product.is_active == True)  # type: ignore
    if normalized_query:
        stmt = stmt.where(
            _normalized_product_name_sql().like(
                f"%{_escape_like(normalized_query)}%", escape="\\"
            )
        )
    products = session.exec(stmt).all()
    matches = []
    for product in products:
        normalized_name = _normalize_product_search(product.name)
        if normalized_query and normalized_query not in normalized_name:
            continue
        prefix_rank = 0 if normalized_query and normalized_name.startswith(normalized_query) else 1
        matches.append((prefix_rank, _persian_product_sort_key(product.name), product))
    matches.sort(key=lambda row: (row[0], row[1]))
    return [product for _, _, product in matches]


@app.get("/api/search-products")
def search_products(q: str = "", user: User = Depends(require_any_permission("search", "quick_sale", "full_sale", "view_products"))):
    with Session(engine) as session:
        products = _find_products_by_name(session, q)
    return [{"id": product.id, "name": product.name, "price": product.price,
             "stock_quantity": product.stock_quantity} for product in products]


@app.get("/api/search-products/export/{file_format}")
def search_products_export(file_format: str, q: str = "", user: User = Depends(require_any_permission("search", "quick_sale", "full_sale", "view_products"))):
    if file_format not in {"csv", "xlsx"}:
        raise HTTPException(404, "فرمت خروجی پشتیبانی نمی‌شود")
    with Session(engine) as session:
        products = _find_products_by_name(session, q)
    headers = ["شناسه کالا", "نام کالا", "قیمت فروش", "موجودی"]
    rows = [[product.id, product.name, product.price, product.stock_quantity] for product in products]
    return export_response(headers, rows, "product-search", file_format, sheet_name="جستجوی کالا")


# API: columns (by virtual item fields)

@app.get("/api/columns")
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


# API: create invoice (substitute /api/sale)

@app.post("/api/sale/invoice")
async def create_invoice(request: Request, user: User = Depends(require_user)):
    verify_csrf_header(request)
    body = await request.json()

    source = body.get("source", "quick")
    if source not in ("quick", "full"):
        source = "quick"
    needed = "quick_sale" if source == "quick" else "full_sale"
    if not user.has_permission(needed):
        raise HTTPException(403, "دسترسی به این فرم را ندارید")

    raw_items = body.get("items") or []
    if not raw_items:
        raise HTTPException(400, "سبد خرید خالی است")

    sale_values_in = body.get("sale_values") or {}
    try:
        invoice_discount_amount = int(body.get("invoice_discount_amount", 0) or 0)
    except (ValueError, TypeError):
        raise HTTPException(400, "تخفیف کل فاکتور نامعتبر است")
    if invoice_discount_amount < 0:
        raise HTTPException(400, "تخفیف کل فاکتور نمی‌تواند منفی باشد")
    edited = bool(body.get("datetime_edited", False))
    created_at_str = body.get("created_at")
    if edited and created_at_str:
        try:
            created_at = datetime.fromisoformat(created_at_str.replace("Z", ""))
            if created_at.tzinfo is not None:
                created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
        except (ValueError, TypeError):
            raise HTTPException(400, "تاریخ نامعتبر")
    else:
        created_at = utcnow()

    customer_id_raw = body.get("customer_id")
    try:
        customer_id = int(customer_id_raw) if customer_id_raw not in (None, "", 0, "0") else None
    except (ValueError, TypeError):
        raise HTTPException(400, "مشتری انتخاب‌شده نامعتبر است")

    validated = []
    stock_warnings = []
    wallet_customer_name = None
    with Session(engine) as s:
        customer = s.get(Customer, customer_id) if customer_id is not None else None
        if customer_id is not None and (not customer or not customer.is_active):
            raise HTTPException(400, "مشتری پیدا نشد یا غیرفعال است")
        all_columns = _get_columns(s)
        sale_cols = {c.id: c for c in all_columns if c.scope == "sale"}
        item_cols = {c.id: c for c in all_columns if c.scope == "item"}

        for c in sale_cols.values():
            if c.required and not str(sale_values_in.get(str(c.id), "")).strip():
                raise HTTPException(400, f"فیلد «{c.name}» الزامی است")

        products_by_id = {}
        quantities_by_product = {}
        for raw in raw_items:
            try:
                pid = raw.get("product_id")
                pid = int(pid) if pid else None
                qty = int(raw.get("quantity", 1))
                manual = int(raw.get("manual_unit_price", 0))
                discount = int(raw.get("discount_per_unit", 0))
                line_discount = int(raw.get("discount_total", 0) or 0)
                db_price_override = raw.get("db_unit_price", None)
                db_price_override = int(db_price_override) if db_price_override not in (None, "") else None
            except (ValueError, TypeError):
                raise HTTPException(400, "اطلاعات یکی از اقلام نامعتبر است")

            if qty < 1:
                raise HTTPException(400, "تعداد باید حداقل ۱ باشد")
            if manual < 0 or discount < 0 or line_discount < 0 or (db_price_override is not None and db_price_override < 0):
                raise HTTPException(400, "قیمت و تخفیف نمی‌توانند منفی باشند")
            if discount > manual:
                raise HTTPException(400, "تخفیف هر واحد بیشتر از قیمت است")
            line_base_before_global = (manual - discount) * qty
            if line_discount > line_base_before_global:
                raise HTTPException(400, "تخفیف کل ردیف بیشتر از مبلغ همان ردیف است")

            product = None
            db_price = None
            purchase_price = None
            pname = ""
            if pid:
                product = products_by_id.get(pid) or s.get(Product, pid)
                if not product or not product.is_active:
                    raise HTTPException(400, f"محصول #{pid} یافت نشد یا غیرفعال است")
                products_by_id[pid] = product
                # db_unit_price and product_name are invoice snapshots; editing them
                # must never modify the master product record.
                db_price = db_price_override if "db_unit_price" in raw else product.price
                purchase_price = product.purchase_price
                pname = str(raw.get("product_name") or product.name).strip()
                if not pname:
                    raise HTTPException(400, "نام کالا نمی‌تواند خالی باشد")
                quantities_by_product[pid] = quantities_by_product.get(pid, 0) + qty
            else:
                # Ad-hoc items are intentionally allowed and do not affect inventory
                pname = str(raw.get("product_name", "")).strip()
                db_price = db_price_override
                if not pname:
                    raise HTTPException(400, "نام کالا نمی‌تواند خالی باشد")

            final = manual - discount
            custom = {}
            for cid_str, value in (raw.get("custom_values") or {}).items():
                try:
                    cid = int(cid_str)
                except (ValueError, TypeError):
                    continue
                if cid in item_cols and str(value).strip():
                    custom[cid] = str(value).strip()
            for cid, col in item_cols.items():
                if col.required and not custom.get(cid):
                    raise HTTPException(400, f"فیلد «{col.name}» برای «{pname}» الزامی است")

            validated.append({
                "product_id": pid,
                "product_name": pname,
                "quantity": qty,
                "db_unit_price": db_price,
                "purchase_unit_price": purchase_price,
                "inventory_deducted": bool(product),
                "manual_unit_price": manual,
                "discount_per_unit": discount,
                "discount_total": line_discount,
                "final_unit_price": final,
                "custom_values": custom,
            })


        line_amounts = [max(0, v["final_unit_price"] * v["quantity"] - v["discount_total"]) for v in validated]
        subtotal_after_item_discounts = sum(line_amounts)
        if invoice_discount_amount > subtotal_after_item_discounts:
            raise HTTPException(400, "تخفیف کل فاکتور بیشتر از مبلغ سبد خرید است")
        allocations = [0] * len(validated)
        if invoice_discount_amount and subtotal_after_item_discounts:
            remainders = []
            for index, line_amount in enumerate(line_amounts):
                numerator = invoice_discount_amount * line_amount
                allocations[index] = numerator // subtotal_after_item_discounts
                remainders.append((numerator % subtotal_after_item_discounts, index))
            leftover = invoice_discount_amount - sum(allocations)
            for _, index in sorted(remainders, reverse=True)[:leftover]:
                allocations[index] += 1
        for index, values in enumerate(validated):
            values["invoice_discount_share"] = allocations[index]
            values["final_line_total"] = max(0, line_amounts[index] - allocations[index])

        payable_total = max(0, subtotal_after_item_discounts - invoice_discount_amount)
        payment_method = str(body.get("payment_method", "cash")).strip().lower()
        if payment_method not in ("cash", "wallet", "mixed"):
            raise HTTPException(400, "روش پرداخت نامعتبر است")
        try:
            requested_cash = int(str(body.get("cash_paid", 0) or 0).replace(",", "").strip())
            requested_wallet = int(str(body.get("wallet_paid", 0) or 0).replace(",", "").strip())
        except (ValueError, TypeError):
            raise HTTPException(400, "مبلغ پرداخت نامعتبر است")
        if payment_method == "cash":
            cash_paid, wallet_paid = payable_total, 0
        elif payment_method == "wallet":
            cash_paid, wallet_paid = 0, payable_total
        else:
            cash_paid, wallet_paid = requested_cash, requested_wallet
        if cash_paid < 0 or wallet_paid < 0 or cash_paid + wallet_paid != payable_total:
            raise HTTPException(400, "مجموع پرداخت نقدی و کیف پول باید دقیقاً برابر مبلغ فاکتور باشد")
        if wallet_paid > 0 and not customer:
            raise HTTPException(400, "برای پرداخت از کیف پول، ابتدا مشتری را انتخاب کنید")
        wallet_balance_before = _wallet_balance(s, customer.id) if customer and wallet_paid > 0 else 0
        wallet_balance_after = wallet_balance_before - wallet_paid if customer and wallet_paid > 0 else wallet_balance_before
        wallet_negative_warning = bool(wallet_paid > 0 and wallet_balance_after < 0)
        wallet_customer_name = customer.full_name if customer and wallet_paid else None

        # The invoice, wallet entry and stock updates are committed as one transaction
        sale = Sale(created_at=created_at, created_by_id=user.id,
                    discount_amount=invoice_discount_amount, customer_id=customer.id if customer else None,
                    cash_paid=cash_paid, wallet_paid=wallet_paid)
        s.add(sale)
        s.flush()
        sale_id = sale.id
        if wallet_paid > 0 and customer:
            s.add(WalletTransaction(
                customer_id=customer.id, amount=-wallet_paid, kind="sale_payment",
                reference_type="sale", reference_id=sale_id,
                note=f"پرداخت کیف پول بابت فاکتور {sale_id}", created_by_id=user.id,
            ))

        for values in validated:
            custom = values.pop("custom_values", {})
            item = SaleItem(sale_id=sale_id, **values)
            s.add(item)
            s.flush()
            for cid, value in custom.items():
                s.add(SaleItemValue(item_id=item.id, column_id=cid, value=value))

        for pid, sold_qty in quantities_by_product.items():
            product = products_by_id[pid]
            # Use an atomic SQL arithmetic update so simultaneous sales cannot overwrite
            # each other's stock deductions
            s.exec(
                sa_update(Product).where(Product.id == pid).values(
                    stock_quantity=Product.stock_quantity - sold_qty,
                    updated_at=utcnow(), updated_by_id=user.id,
                ).execution_options(synchronize_session=False)
            )
            s.refresh(product)
            new_stock = int(product.stock_quantity or 0)
            previous_stock = new_stock + sold_qty
            s.add(InventoryMovement(
                product_id=pid, quantity_change=-sold_qty,
                reason="sale", reference_type="sale", reference_id=sale_id,
                note=f"فروش فاکتور شماره {sale_id}", created_by_id=user.id,
            ))
            if new_stock < 0:
                stock_warnings.append({
                    "product_name": product.name,
                    "previous_stock": previous_stock,
                    "sold_quantity": sold_qty,
                    "new_stock": new_stock,
                })

        for cid_str, value in sale_values_in.items():
            try:
                cid = int(cid_str)
            except (ValueError, TypeError):
                continue
            text_value = str(value).strip()
            if cid in sale_cols and text_value:
                s.add(SaleValue(sale_id=sale_id, column_id=cid, value=text_value))
        s.commit()

    total_discount = (sum(v["discount_per_unit"] * v["quantity"] + v["discount_total"] for v in validated)
                      + invoice_discount_amount)
    write_audit(engine, request, "sale.create_invoice", user=user,
                target_type="sale", target_id=sale_id,
                metadata_json=json.dumps({
                    "items_count": len(validated),
                    "total_discount": total_discount,
                    "customer_id": customer_id,
                    "cash_paid": cash_paid,
                    "wallet_paid": wallet_paid,
                    "wallet_balance_after": wallet_balance_after if wallet_paid else None,
                    "stock_warnings": stock_warnings,
                }, ensure_ascii=False))
    if edited:
        write_audit(engine, request, "sale.datetime_edited", user=user,
                    target_type="sale", target_id=sale_id,
                    metadata_json=json.dumps({"created_at": created_at.isoformat()}, ensure_ascii=False))
    if total_discount > 0:
        write_audit(engine, request, "sale.discount_given", user=user,
                    target_type="sale", target_id=sale_id,
                    metadata_json=json.dumps({"total_discount": total_discount}, ensure_ascii=False))

    return {
        "sale_id": sale_id,
        "redirect": f"/{source}",
        "invoice_url": f"/invoice/{sale_id}",
        "stock_warnings": stock_warnings,
        "wallet_warning": wallet_negative_warning,
        "wallet_balance_after": wallet_balance_after if wallet_paid else None,
        "wallet_customer": wallet_customer_name,
    }



# API: edit an existing invoice. Only invoice snapshots and related ledgers are updated.
@app.post("/api/sales/{sale_id}/edit")
async def edit_sale_invoice(sale_id: int, request: Request, user: User = Depends(require_permission("edit_sale"))):
    verify_csrf_header(request)

    body = await request.json()
    customer_id_raw = body.get("customer_id")
    try:
        requested_customer_id = int(customer_id_raw) if customer_id_raw not in (None, "", 0, "0") else None
    except (ValueError, TypeError):
        raise HTTPException(400, "مشتری انتخاب‌شده نامعتبر است")
    raw_items = body.get("items") or []
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(400, "فاکتور باید حداقل یک قلم داشته باشد")
    try:
        invoice_discount_amount = int(body.get("invoice_discount_amount", 0) or 0)
    except (ValueError, TypeError):
        raise HTTPException(400, "تخفیف کل فاکتور نامعتبر است")
    if invoice_discount_amount < 0:
        raise HTTPException(400, "تخفیف کل فاکتور نمی‌تواند منفی باشد")

    stock_adjustments = []
    with Session(engine) as s:
        sale = s.get(Sale, sale_id)
        if not sale:
            raise HTTPException(404, "فاکتور پیدا نشد")
        old_customer_id = sale.customer_id
        new_customer = s.get(Customer, requested_customer_id) if requested_customer_id else None
        if requested_customer_id is not None and not new_customer:
            raise HTTPException(400, "مشتری انتخاب‌شده پیدا نشد")
        if requested_customer_id != old_customer_id and new_customer and not new_customer.is_active:
            raise HTTPException(400, "امکان اتصال فاکتور به مشتری غیرفعال وجود ندارد")
        # Editing after a return would invalidate the historical return quantities/refunds
        if s.exec(select(SaleReturn).where(SaleReturn.sale_id == sale_id)).first():
            raise HTTPException(400, "این فاکتور مرجوعی ثبت‌شده دارد و برای حفظ سوابق مرجوعی قابل ویرایش نیست")

        existing_items = s.exec(select(SaleItem).where(SaleItem.sale_id == sale_id).order_by(SaleItem.id)).all()
        existing_by_id = {int(it.id): it for it in existing_items}
        sale_columns = {c.id: c for c in _get_columns(s, scope="sale")}
        item_columns = {c.id: c for c in _get_columns(s, scope="item")}

        sale_values_in = body.get("sale_values") or {}
        for cid, col in sale_columns.items():
            if col.required and not str(sale_values_in.get(str(cid), "")).strip():
                raise HTTPException(400, f"فیلد «{col.name}» الزامی است")

        prepared = []
        seen_ids = set()
        old_stock_by_product = {}
        new_stock_by_product = {}
        for old in existing_items:
            if old.product_id and old.inventory_deducted:
                old_stock_by_product[old.product_id] = old_stock_by_product.get(old.product_id, 0) + int(old.quantity or 0)

        for raw in raw_items:
            try:
                item_id = int(raw.get("item_id"))
                qty = int(raw.get("quantity", 1))
                manual = int(raw.get("manual_unit_price", 0))
                discount = int(raw.get("discount_per_unit", 0))
                line_discount = int(raw.get("discount_total", 0) or 0)
                db_raw = raw.get("db_unit_price")
                db_price = int(db_raw) if db_raw not in (None, "") else None
            except (ValueError, TypeError):
                raise HTTPException(400, "اطلاعات یکی از اقلام نامعتبر است")
            if item_id not in existing_by_id or item_id in seen_ids:
                raise HTTPException(400, "یکی از اقلام متعلق به این فاکتور نیست یا تکراری است")
            seen_ids.add(item_id)
            old = existing_by_id[item_id]
            name = str(raw.get("product_name", old.product_name)).strip()
            if not name:
                raise HTTPException(400, "نام کالا نمی‌تواند خالی باشد")
            if qty < 1:
                raise HTTPException(400, "تعداد باید حداقل ۱ باشد")
            if manual < 0 or discount < 0 or line_discount < 0 or (db_price is not None and db_price < 0):
                raise HTTPException(400, "قیمت و تخفیف نمی‌توانند منفی باشند")
            if discount > manual:
                raise HTTPException(400, "تخفیف هر واحد بیشتر از قیمت است")
            final_unit = manual - discount
            if line_discount > final_unit * qty:
                raise HTTPException(400, "تخفیف کل ردیف بیشتر از مبلغ همان ردیف است")

            custom_in = raw.get("custom_values") or {}
            custom = {}
            for cid_raw, value in custom_in.items():
                try:
                    cid = int(cid_raw)
                except (ValueError, TypeError):
                    continue
                if cid in item_columns and str(value).strip():
                    custom[cid] = str(value).strip()
            for cid, col in item_columns.items():
                if col.required and not custom.get(cid):
                    raise HTTPException(400, f"فیلد «{col.name}» برای «{name}» الزامی است")

            if old.product_id and old.inventory_deducted:
                new_stock_by_product[old.product_id] = new_stock_by_product.get(old.product_id, 0) + qty
            prepared.append({
                "item": old, "product_name": name, "quantity": qty,
                "db_unit_price": db_price, "manual_unit_price": manual,
                "discount_per_unit": discount, "discount_total": line_discount,
                "final_unit_price": final_unit, "custom_values": custom,
            })

        # Omitted rows are removed; their linked stock is returned below.
        for old in existing_items:
            if int(old.id) not in seen_ids:
                values = s.exec(select(SaleItemValue).where(SaleItemValue.item_id == old.id)).all()
                for value in values:
                    s.delete(value)
                s.delete(old)

        line_amounts = [max(0, row["final_unit_price"] * row["quantity"] - row["discount_total"])
                        for row in prepared]
        subtotal_after_item_discounts = sum(line_amounts)
        if invoice_discount_amount > subtotal_after_item_discounts:
            raise HTTPException(400, "تخفیف کل فاکتور بیشتر از مبلغ سبد خرید است")
        allocations = [0] * len(prepared)
        if invoice_discount_amount and subtotal_after_item_discounts:
            remainders = []
            for index, line_amount in enumerate(line_amounts):
                numerator = invoice_discount_amount * line_amount
                allocations[index] = numerator // subtotal_after_item_discounts
                remainders.append((numerator % subtotal_after_item_discounts, index))
            leftover = invoice_discount_amount - sum(allocations)
            for _, index in sorted(remainders, reverse=True)[:leftover]:
                allocations[index] += 1

        for index, row in enumerate(prepared):
            item = row["item"]
            item.product_name = row["product_name"]
            item.quantity = row["quantity"]
            item.db_unit_price = row["db_unit_price"]
            item.manual_unit_price = row["manual_unit_price"]
            item.discount_per_unit = row["discount_per_unit"]
            item.discount_total = row["discount_total"]
            item.final_unit_price = row["final_unit_price"]
            item.invoice_discount_share = allocations[index]
            item.final_line_total = max(0, line_amounts[index] - allocations[index])
            old_values = s.exec(select(SaleItemValue).where(SaleItemValue.item_id == item.id)).all()
            for old_value in old_values:
                s.delete(old_value)
            for cid, value in row["custom_values"].items():
                s.add(SaleItemValue(item_id=item.id, column_id=cid, value=value))

        # Reconcile stock using append-only inventory movements.
        for pid in set(old_stock_by_product) | set(new_stock_by_product):
            old_qty = old_stock_by_product.get(pid, 0)
            new_qty = new_stock_by_product.get(pid, 0)
            sold_delta = new_qty - old_qty
            if sold_delta:
                product = s.get(Product, pid)
                if product:
                    s.exec(
                        sa_update(Product).where(Product.id == pid).values(
                            stock_quantity=Product.stock_quantity - sold_delta,
                            updated_at=utcnow(), updated_by_id=user.id,
                        ).execution_options(synchronize_session=False)
                    )
                    s.refresh(product)
                    movement_delta = -sold_delta
                    s.add(InventoryMovement(
                        product_id=pid, quantity_change=movement_delta,
                        reason="sale_edited", reference_type="sale", reference_id=sale_id,
                        note=f"اصلاح موجودی بابت ویرایش فاکتور {sale_id}", created_by_id=user.id,
                    ))
                    if product.stock_quantity < 0:
                        stock_adjustments.append({"product_name": product.name, "new_stock": int(product.stock_quantity)})

        sale.discount_amount = invoice_discount_amount
        payable_total = max(0, subtotal_after_item_discounts - invoice_discount_amount)
        old_wallet_paid = int(getattr(sale, "wallet_paid", 0) or 0)
        new_wallet_paid = min(old_wallet_paid, payable_total)
        customer_changed = requested_customer_id != old_customer_id
        if new_wallet_paid > 0 and requested_customer_id is None:
            raise HTTPException(400, "برای فاکتوری که پرداخت کیف پول دارد، باید مشتری متصل باشد")

        if customer_changed:
            # Keep the wallet ledger append-only: reverse the old customer's historical
            # debit, then apply the still-valid wallet payment to the newly selected customer
            if old_wallet_paid > 0 and old_customer_id is None:
                raise HTTPException(400, "این فاکتور پرداخت کیف پول دارد اما مشتری قبلی آن مشخص نیست؛ ابتدا سوابق باید بررسی شود")
            if old_wallet_paid > 0 and old_customer_id is not None:
                s.add(WalletTransaction(
                    customer_id=old_customer_id, amount=old_wallet_paid,
                    kind="sale_edit_customer_transfer", reference_type="sale", reference_id=sale_id,
                    note=f"برگشت اصلاحی پرداخت کیف پول بابت تغییر مشتری فاکتور {sale_id}",
                    created_by_id=user.id,
                ))
            if new_wallet_paid > 0 and requested_customer_id is not None:
                s.add(WalletTransaction(
                    customer_id=requested_customer_id, amount=-new_wallet_paid,
                    kind="sale_edit_customer_transfer", reference_type="sale", reference_id=sale_id,
                    note=f"ثبت اصلاحی پرداخت کیف پول بابت اتصال فاکتور {sale_id}",
                    created_by_id=user.id,
                ))
            sale.customer_id = requested_customer_id
        elif old_wallet_paid != new_wallet_paid:
            if not sale.customer_id:
                raise HTTPException(400, "این فاکتور پرداخت کیف پول دارد اما مشتری متصل ندارد؛ ابتدا سوابق آن باید بررسی شود")
            # Preserve the existing wallet ledger: append only the difference
            s.add(WalletTransaction(
                customer_id=sale.customer_id,
                amount=old_wallet_paid - new_wallet_paid,
                kind="sale_edit_adjustment", reference_type="sale", reference_id=sale_id,
                note=f"تعدیل پرداخت کیف پول بابت ویرایش فاکتور {sale_id}",
                created_by_id=user.id,
            ))
        sale.wallet_paid = new_wallet_paid
        if sale.cash_paid is not None or new_wallet_paid > 0:
            sale.cash_paid = payable_total - new_wallet_paid

        old_sale_values = s.exec(select(SaleValue).where(SaleValue.sale_id == sale_id)).all()
        for old_value in old_sale_values:
            s.delete(old_value)
        for cid_raw, value in sale_values_in.items():
            try:
                cid = int(cid_raw)
            except (ValueError, TypeError):
                continue
            text_value = str(value).strip()
            if cid in sale_columns and text_value:
                s.add(SaleValue(sale_id=sale_id, column_id=cid, value=text_value))

        s.commit()

    write_audit(engine, request, "sale.edit_invoice", user=user,
                target_type="sale", target_id=sale_id,
                metadata_json=json.dumps({
                    "items_count": len(prepared),
                    "invoice_discount": invoice_discount_amount,
                    "wallet_paid": new_wallet_paid,
                    "old_customer_id": old_customer_id,
                    "new_customer_id": requested_customer_id,
                    "customer_changed": customer_changed,
                    "stock_adjustments": stock_adjustments,
                }, ensure_ascii=False))
    return {"ok": True, "redirect": f"/sales/{sale_id}", "invoice_url": f"/invoice/{sale_id}",
            "stock_warnings": stock_adjustments}


# API: delete sale (by backup)

@app.post("/api/sale/delete")
async def delete_sale(request: Request, user: User = Depends(require_permission("delete_sale"))):
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token", "")))
    try:
        sid = int(str(form.get("sale_id")))
    except (ValueError, TypeError):
        raise HTTPException(400, "شناسه فروش نامعتبر است")

    with Session(engine) as s:
        sale = s.get(Sale, sid)
        if not sale:
            raise HTTPException(404, "فروش پیدا نشد")
        if s.exec(select(SaleReturn).where(SaleReturn.sale_id == sid)).first():
            raise HTTPException(400, "برای فاکتوری که مرجوعی ثبت‌شده دارد، حذف انجام نمی‌شود")

        wallet_paid_for_sale = int(getattr(sale, "wallet_paid", 0) or 0)
        refund_wallet_on_delete = str(form.get("refund_wallet", "")).lower() in ("on", "1", "true", "yes")
        if wallet_paid_for_sale > 0 and not user.is_owner():
            raise HTTPException(403, "حذف فاکتور پرداخت‌شده از کیف پول فقط با دسترسی مالک و تصمیم بازپرداخت ممکن است")
        if refund_wallet_on_delete and wallet_paid_for_sale > 0 and not sale.customer_id:
            raise HTTPException(400, "این فاکتور مشتری متصل ندارد و بازپرداخت کیف پول ممکن نیست")

        items = s.exec(select(SaleItem).where(SaleItem.sale_id == sid)).all()
        item_ids = [it.id for it in items]
        item_values = []
        if item_ids:
            item_values = s.exec(
                select(SaleItemValue).where(SaleItemValue.item_id.in_(item_ids))  # type: ignore
            ).all()
        vals = s.exec(select(SaleValue).where(SaleValue.sale_id == sid)).all()

        backup = {
            "sale": {
                "id": sale.id,
                "created_at": sale.created_at.isoformat(),
                "created_by_id": sale.created_by_id,
                "note": sale.note,
                "discount_amount": int(getattr(sale, "discount_amount", 0) or 0),
                "customer_id": getattr(sale, "customer_id", None),
                "cash_paid": getattr(sale, "cash_paid", None),
                "wallet_paid": wallet_paid_for_sale,
                "wallet_refunded_on_delete": bool(refund_wallet_on_delete and wallet_paid_for_sale > 0),
            },
            "items": [
                {
                    "old_item_id": it.id,
                    "product_id": it.product_id,
                    "product_name": it.product_name,
                    "quantity": it.quantity,
                    "db_unit_price": it.db_unit_price,
                    "purchase_unit_price": it.purchase_unit_price,
                    "inventory_deducted": bool(it.inventory_deducted),
                    "manual_unit_price": it.manual_unit_price,
                    "discount_per_unit": it.discount_per_unit,
                    "discount_total": int(getattr(it, "discount_total", 0) or 0),
                    "invoice_discount_share": int(getattr(it, "invoice_discount_share", 0) or 0),
                    "final_line_total": getattr(it, "final_line_total", None),
                    "final_unit_price": it.final_unit_price,
                } for it in items
            ],
            "item_values": [
                {"item_id": iv.item_id, "column_id": iv.column_id, "value": iv.value}
                for iv in item_values
            ],
            "values": [{"column_id": v.column_id, "value": v.value} for v in vals],
        }
        s.add(DeletedSale(
            original_sale_id=sid,
            data_json=json.dumps(backup, ensure_ascii=False),
            deleted_by_id=user.id,
        ))
        if wallet_paid_for_sale > 0 and sale.customer_id:
            s.add(WalletTransaction(
                customer_id=sale.customer_id,
                amount=wallet_paid_for_sale if refund_wallet_on_delete else 0,
                kind="sale_delete_refund" if refund_wallet_on_delete else "sale_delete_no_refund",
                reference_type="sale", reference_id=sid,
                note=(f"بازپرداخت کیف پول بابت حذف فاکتور {sid}" if refund_wallet_on_delete
                      else f"حذف فاکتور {sid} بدون بازپرداخت مبلغ کیف پول"),
                created_by_id=user.id,
            ))

        # Put back stock only for sales made after inventory tracking was enabled
        for it in items:
            if it.inventory_deducted and it.product_id:
                product = s.get(Product, it.product_id)
                if product:
                    s.exec(
                        sa_update(Product).where(Product.id == product.id).values(
                            stock_quantity=Product.stock_quantity + it.quantity,
                            updated_at=utcnow(), updated_by_id=user.id,
                        ).execution_options(synchronize_session=False)
                    )
                    s.refresh(product)
                    s.add(InventoryMovement(
                        product_id=product.id, quantity_change=it.quantity,
                        reason="sale_deleted", reference_type="deleted_sale", reference_id=sid,
                        note=f"بازگشت موجودی بابت حذف فاکتور {sid}", created_by_id=user.id,
                    ))

        for iv in item_values:
            s.delete(iv)
        for it in items:
            s.delete(it)
        for value in vals:
            s.delete(value)
        s.delete(sale)
        s.commit()

    write_audit(engine, request, "sale.delete", user=user, target_type="sale", target_id=sid)
    return RedirectResponse("/sales", status_code=303)


# API: advanced search

def _advanced_search_matching_sale_ids(session: Session, filters: list) -> list[int]:
    all_sales = session.exec(select(Sale.id)).all()
    result: set[int] | None = None

    for i, f in enumerate(filters):
        if not isinstance(f, dict):
            continue
        col_id = f.get("colId")
        op = f.get("op", "=")
        val = str(f.get("value", ""))
        logic = (f.get("logic") or "AND").upper() if i > 0 else "AND"

        ids: set[int] = set()
        if isinstance(col_id, str) and col_id.startswith("item:"):
            field = col_id.split(":", 1)[1]
            if field not in ITEM_FIELDS:
                continue
            field_obj = getattr(SaleItem, field)
            value_stmt = select(SaleItem.sale_id)
            if op == "=":
                if field == "product_name":
                    value_stmt = value_stmt.where(field_obj == val)
                else:
                    numeric_value = _to_int(val)
                    if numeric_value is not None:
                        value_stmt = value_stmt.where(field_obj == numeric_value)
            elif op == "IN":
                values = _parse_in_values(f.get("value", ""))
                if field == "product_name":
                    value_stmt = value_stmt.where(field_obj.in_(values))
                else:
                    numeric_values = [_to_int(item) for item in values]
                    numeric_values = [item for item in numeric_values if item is not None]
                    value_stmt = value_stmt.where(field_obj.in_(numeric_values))
            elif op == "like":
                if field == "product_name":
                    value_stmt = value_stmt.where(field_obj.like(f"%{_escape_like(val)}%", escape="\\"))
                else:
                    continue
            elif op in (">", "<", ">=", "<="):
                if field == "product_name":
                    continue
                try:
                    numeric_value = float(val)
                except ValueError:
                    continue
                numeric_column = cast(field_obj, Float)
                value_stmt = value_stmt.where({
                    ">": numeric_column > numeric_value,
                    "<": numeric_column < numeric_value,
                    ">=": numeric_column >= numeric_value,
                    "<=": numeric_column <= numeric_value,
                }[op])
            ids = set(session.exec(value_stmt).all())
        else:
            try:
                column_id = int(col_id)
            except (ValueError, TypeError):
                continue
            value_stmt = select(SaleValue.sale_id).where(SaleValue.column_id == column_id)
            if op == "=":
                value_stmt = value_stmt.where(SaleValue.value == val)
            elif op == "IN":
                values = _parse_in_values(f.get("value", ""))
                value_stmt = value_stmt.where(SaleValue.value.in_(values))
            elif op == "like":
                value_stmt = value_stmt.where(SaleValue.value.like(f"%{_escape_like(val)}%", escape="\\"))
            elif op in (">", "<", ">=", "<="):
                try:
                    numeric_value = float(val)
                except ValueError:
                    continue
                numeric_column = cast(SaleValue.value, Float)
                value_stmt = value_stmt.where({
                    ">": numeric_column > numeric_value,
                    "<": numeric_column < numeric_value,
                    ">=": numeric_column >= numeric_value,
                    "<=": numeric_column <= numeric_value,
                }[op])
            ids = set(session.exec(value_stmt).all())

        if result is None:
            result = ids
        elif logic == "OR":
            result |= ids
        elif logic == "NOT":
            result -= ids
        else:
            result &= ids
        if result == set():
            break

    if result is None:
        result = set(all_sales)
    return sorted(result, reverse=True)


def _advanced_search_export_dataset(filters: list) -> tuple[list[str], list[list]]:
    with Session(engine) as session:
        sale_ids = _advanced_search_matching_sale_ids(session, filters)
        sale_columns = _get_columns(session, scope="sale")
        item_columns = _get_columns(session, scope="item")
        headers = [
            "شماره فاکتور", "تاریخ", "نام مشتری", "پرداخت نقدی", "پرداخت کیف پول",
            "نام کالا", "تعداد", "قیمت دیتابیس", "قیمت فروش", "تخفیف هر واحد",
            "تخفیف کل ردیف", "سهم تخفیف فاکتور", "مبلغ نهایی ردیف",
        ]
        headers += [f"فاکتور: {column.name}" for column in sale_columns]
        headers += [f"قلم: {column.name}" for column in item_columns]
        rows: list[list] = []

        for sale_id in sale_ids:
            sale = session.get(Sale, sale_id)
            if not sale:
                continue
            customer = session.get(Customer, sale.customer_id) if sale.customer_id else None
            items = session.exec(select(SaleItem).where(SaleItem.sale_id == sale_id).order_by(SaleItem.id)).all()
            sale_values = {
                value.column_id: value.value
                for value in session.exec(select(SaleValue).where(SaleValue.sale_id == sale_id)).all()
            }
            if not items:
                items = [None]
            for index, item in enumerate(items):
                item_values = {}
                if item is not None:
                    item_values = {
                        value.column_id: value.value
                        for value in session.exec(select(SaleItemValue).where(SaleItemValue.item_id == item.id)).all()
                    }
                row = [
                    sale.id, sale.created_at, customer.full_name if customer else "",
                    sale.cash_paid, int(getattr(sale, "wallet_paid", 0) or 0),
                    item.product_name if item else "", item.quantity if item else None,
                    item.db_unit_price if item else None, item.manual_unit_price if item else None,
                    item.discount_per_unit if item else None,
                    int(getattr(item, "discount_total", 0) or 0) if item else None,
                    int(getattr(item, "invoice_discount_share", 0) or 0) if item else (int(sale.discount_amount or 0) if index == 0 else 0),
                    (int(item.final_line_total) if getattr(item, "final_line_total", None) is not None else
                     item.final_unit_price * item.quantity - int(getattr(item, "discount_total", 0) or 0) - int(getattr(item, "invoice_discount_share", 0) or 0)) if item else None,
                ]
                row += [sale_values.get(column.id, "") for column in sale_columns]
                row += [item_values.get(column.id, "") for column in item_columns]
                rows.append(row)
    return headers, rows


@app.post("/api/search-advanced")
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


@app.post("/api/search-advanced/export.csv")
async def search_advanced_export_csv(request: Request, user: User = Depends(require_permission("search"))):
    verify_csrf_header(request)
    body = await request.json()
    filters = body.get("filters", []) if isinstance(body, dict) else []
    if not isinstance(filters, list):
        raise HTTPException(400, "ساختار فیلترها معتبر نیست")
    headers, rows = _advanced_search_export_dataset(filters)
    return export_response(headers, rows, "advanced-search", "csv", sheet_name="جستجو")


@app.post("/api/search-advanced/export.xlsx")
async def search_advanced_export_xlsx(request: Request, user: User = Depends(require_permission("search"))):
    verify_csrf_header(request)
    body = await request.json()
    filters = body.get("filters", []) if isinstance(body, dict) else []
    if not isinstance(filters, list):
        raise HTTPException(400, "ساختار فیلترها معتبر نیست")
    headers, rows = _advanced_search_export_dataset(filters)
    return export_response(headers, rows, "advanced-search", "xlsx", sheet_name="جستجو")

# API: admin columns/products

@app.post("/api/column/add")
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


@app.post("/api/column/delete")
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


def _parse_optional_amount(raw, field_label: str) -> int | None:
    text_value = str(raw or "").strip().replace(",", "").replace("٬", "")
    if not text_value:
        return None
    value = _to_int(text_value)
    if value is None or value < 0:
        raise HTTPException(400, f"{field_label} نامعتبر است")
    return value


def _parse_stock_value(raw, field_label: str = "موجودی") -> int:
    value = _to_int(str(raw or "0").strip().replace(",", "").replace("٬", ""))
    if value is None:
        raise HTTPException(400, f"{field_label} نامعتبر است")
    return value


@app.post("/api/product/add")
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


@app.post("/api/product/{pid}/update")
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


@app.post("/api/product/delete")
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


@app.post("/api/product/{pid}/activate")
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


@app.get("/api/product/{pid}/history")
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


@app.get("/api/product/{pid}/stock-history")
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



@app.post("/api/owner/near-border-settings/update")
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


@app.post("/api/owner/return-settings/update")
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


# Owner routes

@app.get("/owner", response_class=HTMLResponse)
def owner_dashboard(request: Request, user: User = Depends(require_permission("view_owner_dashboard"))):
    with Session(engine) as s:
        users_count = s.exec(select(func.count(User.id)).where(User.is_deleted == False)).one()  # type: ignore
        audit_count = s.exec(select(func.count(AuditLog.id))).one()
        deleted_count = s.exec(select(func.count(DeletedSale.id))).one()
    return render(request, "owner/dashboard.html",
                  users_count=users_count, audit_count=audit_count, deleted_count=deleted_count)


@app.get("/owner/categories", response_class=HTMLResponse)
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


@app.post("/api/owner/categories/add")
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


@app.post("/api/owner/categories/{category_id}/update")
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


@app.post("/api/owner/categories/{category_id}/delete")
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


@app.get("/owner/users", response_class=HTMLResponse)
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


@app.get("/owner/users/new", response_class=HTMLResponse)
def owner_user_new(request: Request, user: User = Depends(require_permission("manage_admins"))):
    permission_groups = _permission_groups_for_manager(user)
    return render(request, "owner/user_form.html", mode="new", u=None,
                  permission_groups=permission_groups, selected_permissions=set(),
                  form_values={}, form_error="")


@app.post("/api/owner/users/add")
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
        # Re-render the form instead of exposing a raw JSON/API error page.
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


@app.get("/owner/users/{user_id}/edit", response_class=HTMLResponse)
def owner_user_edit(user_id: int, request: Request, user: User = Depends(require_permission("manage_admins"))):
    with Session(engine) as s:
        target = _managed_user_or_404(s, user, user_id)
        selected = {key for key in PERMISSION_KEYS if target.has_permission(key)}
        permission_groups = _permission_groups_for_manager(user)
    return render(request, "owner/user_form.html", mode="edit", u=target,
                  permission_groups=permission_groups, selected_permissions=selected,
                  form_values={}, form_error="")


@app.post("/api/owner/users/{user_id}/update")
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


@app.post("/api/owner/users/{user_id}/toggle-active")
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


@app.post("/api/owner/users/{user_id}/delete")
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


@app.post("/api/owner/users/{user_id}/reset-password")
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


@app.get("/owner/settings", response_class=HTMLResponse)
def owner_settings(request: Request, user: User = Depends(require_permission("manage_store_settings"))):
    with Session(engine) as s:
        settings = s.exec(select(StoreSettings)).first()
    return render(request, "owner/settings.html", settings=settings)


@app.post("/api/owner/settings/update")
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


@app.get("/owner/audit", response_class=HTMLResponse)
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


@app.get("/owner/deleted-sales", response_class=HTMLResponse)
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


@app.post("/api/owner/deleted-sales/{did}/restore")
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


# Backup

@app.get("/backup", response_class=HTMLResponse)
def backup_page(request: Request, user: User = Depends(require_permission("manage_backup"))):
    return render(request, "backup.html")


@app.get("/api/backup/download")
def download_backup(request: Request, user: User = Depends(require_permission("manage_backup"))):
    write_audit(engine, request, "backup.download", user=user)
    return FileResponse(str(DATABASE_PATH), filename="backup.db")


@app.post("/api/backup/restore")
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


if __name__ == "__main__":
    uvicorn.run(
        "main:app" if SERVER_RELOAD else app,
        host=SERVER_HOST,
        port=SERVER_PORT,
        reload=SERVER_RELOAD,
        log_level=SERVER_LOG_LEVEL
    )
