"""ShopCRM FastAPI application composition root

Domain endpoints live in app/routes; shared startup, security and business
helpers are initialized here for the route modules
"""

from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from sqlmodel import SQLModel, Session, create_engine, select, func
from sqlalchemy import Float, cast, desc, update as sa_update, and_, or_, exists
from sqlalchemy.exc import IntegrityError
from .permissions import PERMISSION_GROUPS, PERMISSION_KEYS, PERMISSION_LABELS
from .models import (
    User, UserSession, StoreSettings, AuditLog,
    BulkPriceUpdateOperation, BulkPriceUpdateItem,
    Column, Product, Category, ProductCategoryLink, ProductPriceHistory, InventoryMovement,
    Sale, SaleValue, SaleItem, SaleItemValue, DeletedSale,
    SaleReturn, SaleReturnItem, Customer, WalletTransaction,
    CustomStockAlert, Supplier, StockEntry, StockEntryItem, StockEntryHistory,
)
from .analytics import build_analytics_router
from .rate_limit import RateLimiter
from .export_utils import export_response, export_workbook_response
from .audit import write_audit, audit_action_label, audit_target_label
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib, hmac, secrets, io, csv, os, json, sqlite3, re, unicodedata
from html import escape as html_escape
from pathlib import Path
from sqlalchemy.engine import URL

# Configuration

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"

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
        "path": "data/database.db",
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
    """Convert Gregorian date to Jalali (Persian) date"""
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
    """Format a naive-UTC datetime as Jalali date + Tehran time"""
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
    """Normalize Persian/Arabic character variants for product search"""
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
    """Return a stable Persian-alphabet sort key (with other chars after Persian)"""
    normalized = _normalize_product_search(value)
    return tuple(
        _PERSIAN_SORT_ORDER[char] if char in _PERSIAN_SORT_ORDER else 1000 + ord(char)
        for char in normalized
    )

def _normalized_product_name_sql():
    """SQLite expression mirroring the important character normalization rules"""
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

# Dashboard

# Sale forms

# Customers and wallet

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
    """Rebase later price snapshots, skipping deleted/non-applying receipts

A chain can contain several soft-deleted receipts between two active ones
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

# Admin page

# Low stock alerts

# Bulk price update

async def _read_bulk_json(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "داده ارسالی معتبر نیست") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "ساختار داده ارسالی نامعتبر است")
    return payload

# Reports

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

# Invoice / Receipt

# Sales query & export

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

# API: columns (by virtual item fields)

# API: create invoice (substitute /api/sale)

# API: edit an existing invoice. Only invoice snapshots and related ledgers are updated

# API: delete sale (by backup)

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

# API: admin columns/products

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

# Owner routes

# Backup

# Domain routers are imported after shared services are initialized
from .routes import (
    auth as auth_routes,
    dashboard as dashboard_routes,
    customers as customers_routes,
    inventory as inventory_routes,
    catalog as catalog_routes,
    reports as reports_routes,
    sales as sales_routes,
    search as search_routes,
    owner as owner_routes,
    backup as backup_routes,
)

for _route_module in (
    auth_routes, dashboard_routes, customers_routes, inventory_routes,
    catalog_routes, reports_routes, sales_routes, search_routes,
    owner_routes, backup_routes,
):
    app.include_router(_route_module.router)

