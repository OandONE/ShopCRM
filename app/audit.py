"""ثبت لاگ عملیات در جدول AuditLog"""

from typing import Optional
from fastapi import Request
from sqlmodel import Session
from .models import AuditLog, User
from datetime import datetime, timezone


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _client_ip(request: Optional[Request]) -> Optional[str]:
    if not request:
        return None
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else None


def write_audit(
    engine,
    request: Optional[Request],
    action: str,
    user: Optional[User] = None,
    username: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[int] = None,
    metadata_json: Optional[str] = None,
    success: bool = True,
    error_message: Optional[str] = None,
) -> None:
    """
    یه ردیف AuditLog می‌نویسه و بلافاصله commit می‌کنه.
    هرگز raise نمی‌کنه - اگه log شکست بخوره، جریان اصلی ادامه پیدا می‌کنه
    """
    try:
        if user is not None:
            user_id = user.id
            username_snapshot = user.username
        else:
            user_id = None
            username_snapshot = username or "(ناشناس)"

        ip = _client_ip(request)
        ua = request.headers.get("user-agent") if request else None
        lang = request.headers.get("accept-language") if request else None
        referer = request.headers.get("referer") if request else None
        tz = request.cookies.get("tz") if request else None

        entry = AuditLog(
            user_id=user_id,
            username_snapshot=username_snapshot,
            action=action,
            target_type=target_type,
            target_id=target_id,
            metadata_json=metadata_json,
            success=success,
            error_message=error_message,
            ip_address=ip,
            user_agent=ua,
            accept_language=lang,
            referer=referer,
            timezone=tz,
            created_at=_utcnow(),
        )
        with Session(engine) as s:
            s.add(entry)
            s.commit()
    except Exception:
        
        import traceback
        traceback.print_exc()


# Human-readable labels for the activity log. Keep the stored action keys stable
# for filtering and backward compatibility; only their presentation is localized
AUDIT_ACTION_LABELS = {
    "user.login": "ورود موفق",
    "user.login_failed": "تلاش ناموفق برای ورود",
    "user.logout": "خروج از حساب",
    "user.password_change": "تغییر رمز عبور",
    "user.create": "ایجاد ادمین",
    "user.update": "ویرایش ادمین و دسترسی‌ها",
    "user.activate": "فعال‌سازی ادمین",
    "user.suspend": "تعلیق ادمین",
    "user.delete": "حذف ادمین",
    "customer.create": "ثبت مشتری",
    "customer.update": "ویرایش اطلاعات مشتری",
    "supplier.create": "ثبت تأمین‌کننده",
    "supplier.update": "ویرایش تأمین‌کننده",
    "supplier.activate": "فعال‌سازی تأمین‌کننده",
    "supplier.deactivate": "غیرفعال‌سازی تأمین‌کننده",
    "stock_entry.create": "ثبت ورود کالا به انبار",
    "stock_entry.update": "ویرایش ورود کالا به انبار",
    "stock_entry.delete": "حذف ورود کالا از انبار",
    "stock_entry.restore": "بازیابی ورود کالا به انبار",
    "wallet.topup": "شارژ کیف پول مشتری",
    "wallet.return_approved": "تعیین تکلیف و تأیید بازپرداخت",
    "sale.create_invoice": "ثبت فاکتور فروش",
    "sale.edit_invoice": "ویرایش فاکتور فروش",
    "sale.datetime_edited": "ویرایش تاریخ و ساعت فاکتور",
    "sale.discount_given": "اعمال تخفیف روی فاکتور",
    "sale.delete": "حذف فاکتور فروش",
    "sale.return": "ثبت مرجوعی فروش",
    "sale.restore": "بازیابی فروش حذف‌شده",
    "product.create": "افزودن محصول",
    "product.create_from_stock_entry": "افزودن محصول از صفحه ورود کالا",
    "product.update": "ویرایش محصول",
    "product.archive": "بایگانی محصول",
    "product.activate": "فعال‌سازی محصول",
    "product.ignore_low_stock": "نادیده‌گرفتن هشدار کمبود موجودی",
    "product.bulk_price_update": "تغییر گروهی قیمت محصولات",
    "product.bulk_price_update.rollback": "بازگردانی تغییر گروهی قیمت",
    "custom_alert.create": "ایجاد هشدار سفارشی موجودی",
    "custom_alert.delete": "حذف هشدار سفارشی موجودی",
    "column.create": "افزودن ستون سفارشی",
    "column.delete": "حذف ستون سفارشی",
    "category.create": "ایجاد دسته‌بندی محصول",
    "category.update": "ویرایش دسته‌بندی محصول",
    "category.delete": "حذف دسته‌بندی محصول",
    "settings.update": "ذخیره تنظیمات فروشگاه",
    "settings.near_border.update": "تغییر درصد مرز قیمت",
    "settings.return_deduction.update": "تغییر درصد کسر مرجوعی",
    "backup.download": "دانلود نسخه پشتیبان",
    "backup.restore": "بازیابی نسخه پشتیبان",
}

AUDIT_TARGET_LABELS = {
    "user": "ادمین",
    "customer": "مشتری",
    "supplier": "تأمین‌کننده",
    "stock_entry": "ورود کالا به انبار",
    "sale": "فروش / فاکتور",
    "sale_return": "مرجوعی",
    "product": "محصول",
    "column": "ستون سفارشی",
    "bulk_price_update": "عملیات تغییر گروهی قیمت",
    "custom_alert": "هشدار موجودی",
    "category": "دسته‌بندی محصول",
}


def audit_action_label(action: str, target_type: str | None = None) -> str:
    """Return a user-friendly Persian label while preserving the stored key

    Current action keys are translated explicitly. Some older databases can
    contain compact one-character codes; because their meaning cannot safely
    be guessed, keep the exact code visible and add the related object type
    This also keeps A/B/C options distinguishable in the filter dropdown
    """
    raw_action = str(action or "").strip()
    if raw_action in AUDIT_ACTION_LABELS:
        return AUDIT_ACTION_LABELS[raw_action]

    # Be tolerant of case differences in imported legacy rows
    lowered_action = raw_action.lower()
    if lowered_action in AUDIT_ACTION_LABELS:
        return AUDIT_ACTION_LABELS[lowered_action]

    if len(raw_action) == 1 and raw_action.isalpha():
        code = raw_action.upper()
        target_label = AUDIT_TARGET_LABELS.get(target_type or "")
        if target_label:
            return f"عملیات قدیمی روی {target_label} (کد {code})"
        return f"عملیات قدیمی (کد {code})"

    if raw_action:
        return f"عملیات ثبت‌شده ({raw_action})"
    return "عملیات ثبت‌شده"


def audit_target_label(target_type: str | None) -> str:
    if not target_type:
        return "-"
    return AUDIT_TARGET_LABELS.get(target_type, "مورد مرتبط")
