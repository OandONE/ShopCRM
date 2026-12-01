"""Central permission catalogue for ShopCRM"""

PERMISSION_GROUPS = [
    ("فروش و فاکتورها", [
        ("quick_sale", "ثبت فروش سریع"),
        ("full_sale", "ثبت فروش کامل"),
        ("view_sales", "مشاهده فهرست و جزئیات فروش‌ها"),
        ("export_sales", "خروجی گرفتن از فروش‌ها"),
        ("edit_sale", "ویرایش فاکتور ثبت‌شده"),
        ("delete_sale", "حذف فاکتور"),
        ("view_invoice", "مشاهده و چاپ فاکتور"),
    ]),
    ("مرجوعی و بازپرداخت", [
        ("view_returns", "مشاهده مرجوعی‌ها"),
        ("create_return", "ثبت مرجوعی فروش"),
        ("view_wallet_returns", "مشاهده بازپرداخت‌های در انتظار"),
        ("approve_wallet_returns", "تعیین روش و تأیید بازپرداخت"),
    ]),
    ("مشتریان و کیف پول", [
        ("view_customers", "مشاهده مشتریان و سوابق کیف پول"),
        ("create_customer", "افزودن مشتری"),
        ("edit_customer", "ویرایش اطلاعات مشتری"),
        ("topup_wallet", "شارژ کیف پول مشتری"),
    ]),
    ("تأمین‌کنندگان", [
        ("view_suppliers", "مشاهده تأمین‌کنندگان"),
        ("create_supplier", "افزودن تأمین‌کننده"),
        ("edit_supplier", "ویرایش تأمین‌کننده"),
        ("deactivate_supplier", "غیرفعال‌سازی و فعال‌سازی تأمین‌کننده"),
    ]),
    ("ورود کالا به انبار", [
        ("view_stock_entries", "مشاهده سوابق ورود کالا"),
        ("create_stock_entry", "ثبت ورود کالا از تأمین‌کننده"),
        ("edit_stock_entry", "ویرایش ورود کالای ثبت‌شده"),
        ("delete_stock_entry", "حذف ورود کالا"),
        ("restore_stock_entry", "بازیابی ورود کالای حذف‌شده"),
    ]),
    ("محصولات و انبار", [
        ("view_products", "مشاهده فهرست محصولات"),
        ("create_product", "افزودن محصول"),
        ("edit_product", "ویرایش محصول و موجودی"),
        ("delete_product", "حذف محصول"),
        ("view_low_stock", "مشاهده هشدارهای کمبود موجودی"),
        ("manage_stock_alerts", "مدیریت و نادیده‌گرفتن هشدارهای موجودی"),
        ("view_product_history", "مشاهده تاریخچه تغییر قیمت محصول"),
        ("view_stock_history", "مشاهده تاریخچه گردش موجودی"),
        ("bulk_price_update", "تغییر گروهی قیمت محصولات"),
        ("view_purchase_cost", "مشاهده و تغییر قیمت خرید"),
    ]),
    ("جستجو و اطلاعات فرم‌ها", [
        ("search", "جستجو و فیلتر پیشرفته"),
        ("view_current_columns", "مشاهده ستون‌های سفارشی"),
        ("add_column", "افزودن ستون سفارشی"),
        ("delete_column", "حذف ستون سفارشی"),
    ]),
    ("گزارش‌ها", [
        ("view_reports", "مشاهده گزارش‌های فروش"),
        ("view_analytics", "تحلیل پیشرفته و ذخیره تحلیل‌ها"),
    ]),
    ("مدیریت ادمین‌ها", [
        ("view_owner_dashboard", "مشاهده داشبورد مدیریتی"),
        ("manage_admins", "مدیریت ادمین‌های زیرمجموعه و ساخت ادمین"),
    ]),
    ("مدیریت فروشگاه", [
        ("manage_categories", "مدیریت دسته‌بندی محصولات"),
        ("manage_store_settings", "تغییر تنظیمات فروشگاه"),
        ("manage_return_settings", "تغییر تنظیمات مرجوعی و مرز قیمت"),
        ("view_audit", "مشاهده لاگ فعالیت‌ها"),
        ("view_deleted_sales", "مشاهده فروش‌های حذف‌شده"),
        ("restore_deleted_sales", "بازیابی فروش حذف‌شده"),
        ("manage_backup", "دانلود و بازیابی نسخه پشتیبان"),
    ]),
]

PERMISSION_LABELS = {
    key: label
    for _group, items in PERMISSION_GROUPS
    for key, label in items
}
PERMISSION_KEYS = tuple(PERMISSION_LABELS)

# Permissions that older versions exposed without their own independent toggle

# These fallbacks preserve existing administrators' access until an owner saves
# their new, explicit permission set
LEGACY_FALLBACKS = {
    "view_products": ("can_manage_products",),
    "create_product": ("can_manage_products",),
    "edit_product": ("can_manage_products",),
    "delete_product": ("can_manage_products",),
    "view_low_stock": ("can_manage_products",),
    "manage_stock_alerts": ("can_manage_products",),
    "view_product_history": ("can_manage_products",),
    "view_stock_history": ("can_manage_products",),
    "bulk_price_update": ("can_manage_products",),
    "add_column": ("can_manage_columns",),
    "delete_column": ("can_manage_columns",),
    "export_sales": ("can_view_sales",),
    "view_returns": ("can_view_sales",),
    "create_return": ("can_view_sales",),
    "edit_sale": ("can_quick_sale", "can_full_sale"),
    "delete_sale": ("can_view_sales",),
    "view_invoice": ("can_quick_sale", "can_full_sale", "can_view_sales"),
    "view_customers": ("__legacy_authenticated__",),
    "create_customer": ("__legacy_authenticated__",),
    "edit_customer": ("__legacy_authenticated__",),
    "topup_wallet": ("__legacy_authenticated__",),
    "view_analytics": ("can_view_reports",),
    "view_suppliers": ("can_manage_products",),
    "create_supplier": ("can_manage_products",),
    "edit_supplier": ("can_manage_products",),
    "deactivate_supplier": ("can_manage_products",),
    "view_stock_entries": ("can_manage_products",),
    "create_stock_entry": ("can_manage_products",),
    "edit_stock_entry": ("can_manage_products",),
    "delete_stock_entry": ("can_manage_products",),
    "restore_stock_entry": ("can_manage_products",),
}
