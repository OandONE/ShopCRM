/* ShopCRM - invoice cart logic (shared between quick and full) */
(function () {
  'use strict';

  const form = document.getElementById('invoice-form');
  if (!form) return;

  const KIND = form.dataset.kind || 'quick';
  const CART_KEY = 'cart_' + KIND;
  const CSRF = document.querySelector('meta[name="csrf-token"]')?.content || '';

  // number helpers
  const normalizeDigits = (value) => String(value).replace(/[۰-۹٠-٩]/g, ch => {
    const fa = '۰۱۲۳۴۵۶۷۸۹';
    const ar = '٠١٢٣٤٥٦٧٨٩';
    const index = fa.indexOf(ch);
    return String(index >= 0 ? index : ar.indexOf(ch));
  });
  const formatNumber = (n) => {
    const s = normalizeDigits(n).replace(/[^\d-]/g, '');
    return s.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  };
  const parseNumber = (s) => {
    const n = parseInt(normalizeDigits(s).replace(/[^\d-]/g, ''), 10);
    return isNaN(n) ? 0 : n;
  };
  const formatToman = (n) => formatNumber(n) + ' تومان';
  const escapeHtml = (s) =>
    String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;')
             .replace(/>/g,'&gt;').replace(/"/g,'&quot;');

  const formatJalali = (iso) => {
    if (!iso) return '-';
    try {
      return new Intl.DateTimeFormat('fa-IR-u-ca-persian', {
        calendar: 'persian', numberingSystem: 'arabext',
        year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit',
        timeZone: 'Asia/Tehran',
      }).format(new Date(iso));
    } catch { return iso; }
  };

  // cart storage
  let cart = [];
  try { cart = JSON.parse(sessionStorage.getItem(CART_KEY) || '[]'); }
  catch { cart = []; }

  function saveCart() {
    try { sessionStorage.setItem(CART_KEY, JSON.stringify(cart)); } catch {}
  }

  // datetime
  const dtDisplay = document.getElementById('datetime-jalali');
  const dtDisplayRow = document.getElementById('datetime-display');
  const dtEditor = document.getElementById('datetime-editor');
  const dtInput = document.getElementById('datetime-input');
  const dtPreview = document.getElementById('datetime-jalali-preview');
  const dtEditBtn = document.getElementById('datetime-edit');
  const dtApplyBtn = document.getElementById('datetime-apply');
  const dtCancelBtn = document.getElementById('datetime-cancel');
  const dtBadge = document.getElementById('datetime-edited-badge');

  let datetimeEdited = false;
  let customDatetime = null;
  let clockInterval = null;

  function tickClock() {
    if (datetimeEdited) return;
    dtDisplay.textContent = formatJalali(new Date().toISOString());
  }
  function startClock() {
    if (clockInterval) clearInterval(clockInterval);
    tickClock();
    clockInterval = setInterval(tickClock, 1000);
  }
  function stopClock() {
    if (clockInterval) { clearInterval(clockInterval); clockInterval = null; }
  }
  function updateDtPreview() {
    if (!dtInput.value) { dtPreview.textContent = ''; return; }
    try {
      const iso = window.JalaliDatePicker?.tehranLocalToISO(dtInput.value) || new Date(dtInput.value).toISOString();
      dtPreview.textContent = 'معادل شمسی: ' + formatJalali(iso);
    } catch { dtPreview.textContent = ''; }
  }

  if (dtEditBtn) {
    dtEditBtn.addEventListener('click', () => {
      stopClock();
      dtDisplayRow.classList.add('d-none');
      dtEditor.classList.remove('d-none');
      const iso = customDatetime || new Date().toISOString();
      const localValue = window.JalaliDatePicker?.toTehranLocalValue(iso);
      const d = new Date(iso);
      const local = new Date(d.getTime() - d.getTimezoneOffset() * 60000);
      dtInput.value = localValue || local.toISOString().slice(0, 16);
      window.JalaliDatePicker?.refresh(dtInput);
      updateDtPreview();
      (window.JalaliDatePicker?.getDisplayInput(dtInput) || dtInput).focus();
    });
  }
  if (dtInput) dtInput.addEventListener('input', updateDtPreview);
  if (dtApplyBtn) {
    dtApplyBtn.addEventListener('click', () => {
      if (!dtInput.value) return;
      customDatetime = window.JalaliDatePicker?.tehranLocalToISO(dtInput.value) || new Date(dtInput.value).toISOString();
      datetimeEdited = true;
      dtDisplay.textContent = formatJalali(customDatetime);
      dtEditor.classList.add('d-none');
      dtDisplayRow.classList.remove('d-none');
      if (dtBadge) dtBadge.classList.remove('d-none');
    });
  }
  if (dtCancelBtn) {
    dtCancelBtn.addEventListener('click', () => {
      dtEditor.classList.add('d-none');
      dtDisplayRow.classList.remove('d-none');
      if (!datetimeEdited) startClock();
    });
  }
  startClock();

  // product autocomplete
  const prodSearch = document.getElementById('add-product-search');
  const prodDropdown = document.getElementById('add-product-dropdown');
  const prodIdField = document.getElementById('add-product-id');
  const prodNameField = document.getElementById('add-product-name');
  const dbPriceField = document.getElementById('add-db-price');
  const manualPriceField = document.getElementById('add-manual-price');
  const discountField = document.getElementById('add-discount');
  const discountModeField = document.getElementById('add-discount-mode');
  const discountLabel = document.getElementById('add-discount-label');
  const qtyField = document.getElementById('add-qty');
  const stockWarning = document.getElementById('add-stock-warning');

  let selectedProductStock = null;
  let searchTimer = null;
  let lastQuery = '';
  let activeProductIndex = -1;

  if (prodSearch) {
    prodSearch.setAttribute('role', 'combobox');
    prodSearch.setAttribute('aria-autocomplete', 'list');
    prodSearch.setAttribute('aria-controls', 'add-product-dropdown');
    prodSearch.setAttribute('aria-expanded', 'false');
  }

  function hideProdDropdown() {
    activeProductIndex = -1;
    if (prodDropdown) {
      prodDropdown.style.display = 'none';
      prodDropdown.innerHTML = '';
      prodSearch?.setAttribute('aria-expanded', 'false');
      prodSearch?.removeAttribute('aria-activedescendant');
    }
  }

  function updateActiveProduct() {
    const options = [...(prodDropdown?.querySelectorAll('.product-item') || [])];
    options.forEach((option, index) => {
      const active = index === activeProductIndex;
      option.setAttribute('aria-selected', active ? 'true' : 'false');
      if (active) {
        prodSearch.setAttribute('aria-activedescendant', option.id);
        option.scrollIntoView({block: 'nearest'});
      }
    });
    if (activeProductIndex < 0) prodSearch?.removeAttribute('aria-activedescendant');
  }

  function selectProductItem(item) {
    if (!item) return;
    const name = item.dataset.name;
    const pid = item.dataset.id;
    const price = item.dataset.price;
    lastQuery = '';
    selectedProductStock = Number(item.dataset.stock ?? 0);
    prodSearch.value = name;
    prodNameField.value = name;
    prodIdField.value = pid;
    dbPriceField.value = price ? formatNumber(price) : '';
    dbPriceField.classList.add('field-auto');
    manualPriceField.value = price ? formatNumber(price) : '';
    manualPriceField.classList.add('field-auto');
    hideProdDropdown();
    updateStockWarning();
    manualPriceField.focus();
  }

  function renderProdDropdown(items) {
    if (!items.length) { hideProdDropdown(); return; }
    activeProductIndex = -1;
    prodDropdown.setAttribute('role', 'listbox');
    prodDropdown.innerHTML = items.map((p, index) => {
      const safe = escapeHtml(p.name);
      const priceTxt = p.price != null ? formatNumber(p.price) + ' ت' : 'بدون قیمت';
      const stock = Number(p.stock_quantity ?? 0);
      const stockTxt = `موجودی: ${formatNumber(stock)}`;
      return `<div id="add-product-option-${index}" class="product-item" role="option" aria-selected="false" data-id="${p.id}" data-name="${safe}"
                data-price="${p.price ?? ''}" data-stock="${stock}"
                style="padding:10px 14px;cursor:pointer;border-bottom:1px solid #eee">
                <div class="d-flex justify-content-between gap-2">
                  <span>${safe}</span>
                  <small class="text-muted">${priceTxt}</small>
                </div>
                <small class="${stock <= 0 ? 'text-danger' : 'text-secondary'}">${stockTxt}</small>
              </div>`;
    }).join('');
    prodDropdown.style.display = 'block';
    prodSearch.setAttribute('aria-expanded', 'true');
  }

  if (prodSearch) {
    prodSearch.addEventListener('keydown', (event) => {
      const options = [...(prodDropdown?.querySelectorAll('.product-item') || [])];
      if (event.key === 'ArrowDown' && options.length) {
        event.preventDefault();
        activeProductIndex = (activeProductIndex + 1) % options.length;
        updateActiveProduct();
      } else if (event.key === 'ArrowUp' && options.length) {
        event.preventDefault();
        activeProductIndex = activeProductIndex <= 0 ? options.length - 1 : activeProductIndex - 1;
        updateActiveProduct();
      } else if (event.key === 'Enter') {
        event.preventDefault();
        if (options.length) selectProductItem(options[activeProductIndex >= 0 ? activeProductIndex : 0]);
      } else if (event.key === 'Escape' && prodDropdown?.style.display === 'block') {
        event.preventDefault();
        hideProdDropdown();
      }
    });

    prodSearch.addEventListener('input', () => {
      prodIdField.value = '';
      prodNameField.value = prodSearch.value.trim();
      dbPriceField.value = '';
      selectedProductStock = null;
      if (stockWarning) stockWarning.textContent = '';
      dbPriceField.classList.remove('field-auto');
      manualPriceField.classList.remove('field-auto');

      const q = prodSearch.value.trim();
      if (!q) { hideProdDropdown(); lastQuery = ''; return; }
      if (q === lastQuery) return;
      lastQuery = q;
      hideProdDropdown();
      clearTimeout(searchTimer);
      searchTimer = setTimeout(async () => {
        try {
          const res = await fetch('/api/search-products?q=' + encodeURIComponent(q));
          const items = await res.json();
          if (prodSearch.value.trim() === q) renderProdDropdown(items);
        } catch { hideProdDropdown(); }
      }, 120);
    });

    prodDropdown.addEventListener('mousedown', (e) => {
      const item = e.target.closest('.product-item');
      if (!item) return;
      e.preventDefault();
      selectProductItem(item);
    });

    document.addEventListener('click', (e) => {
      if (!prodSearch.contains(e.target) && !prodDropdown.contains(e.target)) {
        hideProdDropdown();
      }
    });
  }

  function updateStockWarning() {
    if (!stockWarning) return;
    if (selectedProductStock === null || !prodIdField.value) {
      stockWarning.textContent = '';
      return;
    }
    const requested = Math.max(1, parseInt(qtyField.value || '1', 10) || 1);
    const remaining = selectedProductStock - requested;
    if (remaining < 0) {
      stockWarning.className = 'small mt-2 text-warning-emphasis';
      stockWarning.textContent = `⚠️ موجودی کافی نیست؛ موجودی فعلی ${formatNumber(selectedProductStock)} است. ثبت فروش انجام می‌شود و موجودی منفی خواهد شد.`;
    } else {
      stockWarning.className = 'small mt-2 text-success';
      stockWarning.textContent = `موجودی فعلی: ${formatNumber(selectedProductStock)} عدد`;
    }
  }

  if (qtyField) qtyField.addEventListener('input', updateStockWarning);

  if (manualPriceField) {
    manualPriceField.addEventListener('input', () => {
      manualPriceField.classList.remove('field-auto');
      manualPriceField.value = formatNumber(parseNumber(manualPriceField.value));
    });
  }
  function updateDiscountModeLabel() {
    if (discountLabel && discountModeField) {
      discountLabel.textContent = discountModeField.value === 'line' ? 'تخفیف کل این ردیف' : 'تخفیف هر واحد';
    }
  }
  if (discountModeField) discountModeField.addEventListener('change', updateDiscountModeLabel);
  updateDiscountModeLabel();
  if (discountField) {
    discountField.addEventListener('input', () => {
      discountField.value = formatNumber(parseNumber(discountField.value));
    });
  }

  // add to cart
  const addBtn = document.getElementById('add-to-cart');
  if (addBtn) {
    addBtn.addEventListener('click', () => {
      const name = (prodNameField.value || prodSearch.value || '').trim();
      if (!name) return alert('نام کالا را وارد کنید');

      const pidRaw = prodIdField.value;
      const pid = pidRaw ? parseInt(pidRaw, 10) : null;
      const dbPrice = dbPriceField.value ? parseNumber(dbPriceField.value) : null;
      const manualPrice = parseNumber(manualPriceField.value);
      const enteredDiscount = parseNumber(discountField.value);
      const qty = parseInt(qtyField.value || '1', 10);
      const discountMode = discountModeField?.value || 'unit';
      const discountPerUnit = discountMode === 'unit' ? enteredDiscount : 0;
      const discountTotal = discountMode === 'line' ? enteredDiscount : 0;

      if (qty < 1) return alert('تعداد حداقل ۱ است');
      if (manualPrice < 0) return alert('قیمت منفی مجاز نیست');
      if (enteredDiscount < 0) return alert('تخفیف منفی مجاز نیست');
      if (discountPerUnit > manualPrice) return alert('تخفیف هر واحد بیشتر از قیمت است');
      if (discountTotal > (manualPrice - discountPerUnit) * qty) return alert('تخفیف کل ردیف بیشتر از مبلغ آن است');

      const custom = {};
      form.querySelectorAll('[data-item-col]').forEach(el => {
        const v = el.value.trim();
        if (v) custom[el.dataset.itemCol] = v;
      });

      const finalPrice = manualPrice - discountPerUnit;
      const existing = discountTotal === 0 ? cart.find(it =>
        it.product_id === pid &&
        it.product_name === name &&
        it.manual_unit_price === manualPrice &&
        it.discount_per_unit === discountPerUnit &&
        Number(it.discount_total || 0) === 0
      ) : null;

      if (existing) {
        existing.quantity += qty;
      } else {
        cart.push({
          product_id: pid,
          product_name: name,
          quantity: qty,
          db_unit_price: dbPrice,
          manual_unit_price: manualPrice,
          discount_per_unit: discountPerUnit,
          discount_total: discountTotal,
          discount_mode: discountMode,
          final_unit_price: finalPrice,
          custom_values: custom,
        });
      }
      saveCart();
      renderCart();

      // reset
      prodSearch.value = '';
      lastQuery = '';
      clearTimeout(searchTimer);
      prodNameField.value = '';
      prodIdField.value = '';
      dbPriceField.value = '';
      selectedProductStock = null;
      if (stockWarning) stockWarning.textContent = '';
      dbPriceField.classList.remove('field-auto');
      manualPriceField.value = '';
      manualPriceField.classList.remove('field-auto');
      discountField.value = '0';
      if (discountModeField) discountModeField.value = 'unit';
      updateDiscountModeLabel();
      qtyField.value = '1';
      form.querySelectorAll('[data-item-col]').forEach(el => el.value = '');
      prodSearch.focus();
    });
  }

  // render cart
  const cartTbody = document.getElementById('cart-tbody');
  const cartEmpty = document.getElementById('cart-empty');
  const cartWrap = document.getElementById('cart-table-wrap');
  const totalDiscountEl = document.getElementById('total-discount');
  const totalFinalEl = document.getElementById('total-final');
  const cartCountEl = document.getElementById('cart-count');
  const submitBtn = document.getElementById('submit-invoice');

  window.__removeFromCart = function (i) {
    cart.splice(i, 1);
    saveCart();
    renderCart();
    window.requestAnimationFrame(() => {
      const removeButtons = cartTbody?.querySelectorAll('button[aria-label^="حذف"]') || [];
      const nextButton = removeButtons[Math.min(i, removeButtons.length - 1)];
      (nextButton || prodSearch)?.focus();
    });
  };

  const invoiceDiscountField = document.getElementById('invoice-discount-amount');
  const invoiceDiscountError = document.getElementById('invoice-discount-error');

  const customerSelect = document.getElementById('invoice-customer-id');
  const customerSearchInput = document.getElementById('invoice-customer-search');
  const customerPicker = document.getElementById('invoice-customer-picker');
  const customerOptionsEl = document.getElementById('invoice-customer-options');
  const customerClearBtn = document.getElementById('invoice-customer-clear');
  const paymentMethodSelect = document.getElementById('invoice-payment-method');
  const cashPartWrap = document.getElementById('invoice-cash-part-wrap');
  const cashPartInput = document.getElementById('invoice-cash-part');
  const customerBalanceEl = document.getElementById('invoice-customer-balance');
  const cashPreviewEl = document.getElementById('invoice-cash-preview');
  const walletPreviewEl = document.getElementById('invoice-wallet-preview');
  const walletWarningEl = document.getElementById('invoice-wallet-warning');
  const paymentErrorEl = document.getElementById('invoice-payment-error');
  let customersById = new Map();
  let invoiceCustomers = [];
  let suppressCustomerFocusOpen = false;
  let paymentValues = {cash: 0, wallet: 0, balanceAfter: 0};
  let mixedCashTouched = false;

  function normalizeCustomerSearch(value) {
    const digitMap = {
      '۰':'0', '۱':'1', '۲':'2', '۳':'3', '۴':'4',
      '۵':'5', '۶':'6', '۷':'7', '۸':'8', '۹':'9',
      '٠':'0', '١':'1', '٢':'2', '٣':'3', '٤':'4',
      '٥':'5', '٦':'6', '٧':'7', '٨':'8', '٩':'9'
    };
    return String(value || '').normalize('NFKC').toLocaleLowerCase('fa')
      .replace(/[۰-۹٠-٩]/g, digit => digitMap[digit])
      .replace(/[\s\u200c\u200e\u200f\u202a-\u202e]/g, '');
  }

  function customerDescription(customer) {
    const raw = String(customer.notes || '').trim();
    if (!raw) return 'برای این مشتری توضیحی ثبت نشده است.';
    return Array.from(raw).slice(0, 200).join('');
  }

  function hideCustomerOptions() {
    customerOptionsEl?.classList.add('d-none');
    customerSearchInput?.setAttribute('aria-expanded', 'false');
  }

  function showCustomerOptions() {
    if (!customerOptionsEl) return;
    customerOptionsEl.classList.remove('d-none');
    customerSearchInput?.setAttribute('aria-expanded', 'true');
  }

  function renderCustomerOptions(query = '') {
    if (!customerOptionsEl) return;

    // Remove Bootstrap tooltip instances before replacing their trigger elements.
    customerOptionsEl.querySelectorAll('[data-bs-toggle="tooltip"]').forEach(el => {
      window.bootstrap?.Tooltip.getInstance(el)?.dispose();
    });

    const normalizedQuery = normalizeCustomerSearch(query);
    const matches = normalizedQuery
      ? invoiceCustomers.filter(customer =>
          normalizeCustomerSearch(customer.full_name).includes(normalizedQuery) ||
          normalizeCustomerSearch(customer.phone).includes(normalizedQuery))
      : invoiceCustomers;
    const visibleCustomers = matches.slice(0, 60);

    if (!visibleCustomers.length) {
      customerOptionsEl.innerHTML = '<div class="customer-picker-hint">مشتری‌ای با این نام یا شماره پیدا نشد.</div>';
      return;
    }

    const hint = matches.length > 60
      ? `<div class="customer-picker-hint">${normalizedQuery ? 'بیش از ۶۰ نتیجه پیدا شد؛ برای دقیق‌تر شدن جستجو، چند حرف یا رقم دیگر وارد کنید.' : 'برای پیدا کردن سریع‌تر، نام یا شماره موبایل را جستجو کنید.'} ۶۰ نتیجه اول نمایش داده شده‌اند.</div>`
      : '';

    customerOptionsEl.innerHTML = hint + visibleCustomers.map(customer => {
      const name = escapeHtml(customer.full_name || 'بدون نام');
      const phone = escapeHtml(customer.phone || 'شماره ثبت نشده');
      const description = escapeHtml(customerDescription(customer));
      const balance = Number(customer.balance || 0);
      const balanceLabel = balance < 0
        ? `بدهی: ${formatToman(Math.abs(balance))}`
        : `موجودی: ${formatToman(balance)}`;
      return `<button type="button" class="dropdown-item customer-picker-option d-flex justify-content-between align-items-center gap-2 py-2"
                      role="option" aria-selected="false" data-customer-id="${customer.id}"
                      data-bs-toggle="tooltip" data-bs-placement="left" data-bs-title="${description}">
                <span class="d-flex flex-column text-truncate">
                  <span class="fw-semibold text-truncate">${name}</span>
                  <span class="small text-body-secondary">${phone}</span>
                </span>
                <span class="small text-body-secondary text-nowrap">${escapeHtml(balanceLabel)}</span>
              </button>`;
    }).join('');

    customerOptionsEl.querySelectorAll('[data-bs-toggle="tooltip"]').forEach(el => {
      if (window.bootstrap?.Tooltip) {
        window.bootstrap.Tooltip.getOrCreateInstance(el, {
          container: 'body', trigger: 'hover focus', placement: 'auto'
        });
      }
    });

    customerOptionsEl.querySelectorAll('[data-customer-id]').forEach((button, index, buttons) => {
      button.addEventListener('click', () => {
        const customer = customersById.get(String(button.dataset.customerId));
        if (!customer) return;
        customerSelect.value = String(customer.id);
        customerSearchInput.value = `${customer.full_name}${customer.phone ? ' · ' + customer.phone : ''}`;
        customerClearBtn?.classList.remove('d-none');
        hideCustomerOptions();
        suppressCustomerFocusOpen = true;
        customerSearchInput?.focus();
        customerSelect.dispatchEvent(new Event('change', {bubbles: true}));
      });
      button.addEventListener('keydown', event => {
        if (event.key === 'ArrowDown') {
          event.preventDefault();
          buttons[Math.min(index + 1, buttons.length - 1)]?.focus();
        } else if (event.key === 'ArrowUp') {
          event.preventDefault();
          if (index === 0) customerSearchInput?.focus();
          else buttons[index - 1]?.focus();
        } else if (event.key === 'Escape') {
          event.preventDefault();
          hideCustomerOptions();
          customerSearchInput?.focus();
        }
      });
    });
  }

  function clearInvoiceCustomer() {
    if (!customerSelect) return;
    customerSelect.value = '';
    if (customerSearchInput) customerSearchInput.value = '';
    customerClearBtn?.classList.add('d-none');
    hideCustomerOptions();
    suppressCustomerFocusOpen = true;
    customerSearchInput?.focus();
    customerSelect.dispatchEvent(new Event('change', {bubbles: true}));
  }

  async function loadInvoiceCustomers() {
    if (!customerSelect) return;
    try {
      const response = await fetch('/api/customers/options');
      if (!response.ok) throw new Error('بارگذاری مشتری‌ها ناموفق بود');
      invoiceCustomers = await response.json();
      customersById = new Map(invoiceCustomers.map(customer => [String(customer.id), customer]));
      renderCustomerOptions('');
      updatePaymentUI();
    } catch (err) {
      if (customerBalanceEl) customerBalanceEl.textContent = 'بارگذاری فهرست مشتری‌ها انجام نشد؛ فاکتور نقدی همچنان قابل ثبت است.';
    }
  }

  customerSearchInput?.addEventListener('focus', () => {
    if (suppressCustomerFocusOpen) {
      suppressCustomerFocusOpen = false;
      return;
    }
    // When a customer is already selected, select its display text so typing replaces it.
    if (customerSelect?.value) {
      customerSearchInput.select();
      renderCustomerOptions('');
    } else {
      renderCustomerOptions(customerSearchInput.value);
    }
    showCustomerOptions();
  });
  customerSearchInput?.addEventListener('click', () => {
    if (customerSelect?.value) {
      customerSearchInput.select();
      renderCustomerOptions('');
      showCustomerOptions();
    }
  });
  customerSearchInput?.addEventListener('input', () => {
    if (customerSelect?.value) {
      customerSelect.value = '';
      customerClearBtn?.classList.add('d-none');
      customerSelect.dispatchEvent(new Event('change', {bubbles: true}));
    }
    renderCustomerOptions(customerSearchInput.value);
    showCustomerOptions();
  });
  customerSearchInput?.addEventListener('keydown', event => {
    if (event.key === 'ArrowDown' && customerOptionsEl && !customerOptionsEl.classList.contains('d-none')) {
      event.preventDefault();
      customerOptionsEl.querySelector('[data-customer-id]')?.focus();
    } else if (event.key === 'Escape') {
      hideCustomerOptions();
    } else if (event.key === 'Enter' && customerOptionsEl && !customerOptionsEl.classList.contains('d-none')) {
      const firstOption = customerOptionsEl.querySelector('[data-customer-id]');
      if (firstOption) {
        event.preventDefault();
        firstOption.click();
      }
    }
  });
  customerClearBtn?.addEventListener('click', clearInvoiceCustomer);
  document.addEventListener('pointerdown', event => {
    if (customerPicker && !customerPicker.contains(event.target)) hideCustomerOptions();
  });

  function getPayableNow() {
    const subtotal = cart.reduce((sum, it) => sum + Math.max(0, Number(it.final_unit_price || 0) * Number(it.quantity || 0) - Number(it.discount_total || 0)), 0);
    return Math.max(0, subtotal - parseNumber(invoiceDiscountField?.value || '0'));
  }

  function updatePaymentUI(payable = getPayableNow()) {
    const method = paymentMethodSelect?.value || 'cash';
    const customerId = customerSelect?.value || '';
    const customer = customersById.get(customerId);
    let cash = 0, wallet = 0;
    if (method === 'wallet') {
      wallet = payable;
    } else if (method === 'mixed') {
      cashPartWrap?.classList.remove('d-none');
      if (!mixedCashTouched && cashPartInput) cashPartInput.value = formatNumber(payable);
      cash = Math.max(0, parseNumber(cashPartInput?.value || '0'));
      wallet = Math.max(0, payable - cash);
    } else {
      cash = payable;
    }
    if (method !== 'mixed') cashPartWrap?.classList.add('d-none');
    const balance = customer ? Number(customer.balance || 0) : 0;
    const balanceAfter = balance - wallet;
    paymentValues = {cash, wallet, balanceAfter};
    if (cashPreviewEl) cashPreviewEl.textContent = formatToman(cash);
    if (walletPreviewEl) walletPreviewEl.textContent = formatToman(wallet);
    if (customerBalanceEl) {
      if (customer) {
        const debtText = balance < 0 ? `بدهی فعلی: ${formatToman(Math.abs(balance))}` : `موجودی فعلی: ${formatToman(balance)}`;
        customerBalanceEl.textContent = debtText + (wallet > 0 ? ` · پس از خرید: ${balanceAfter < 0 ? 'بدهی ' + formatToman(Math.abs(balanceAfter)) : formatToman(balanceAfter)}` : '');
      } else {
        customerBalanceEl.textContent = wallet > 0 ? 'برای استفاده از کیف پول، مشتری را انتخاب کنید.' : 'برای فاکتور نقدی، انتخاب مشتری اختیاری است.';
      }
    }
    walletWarningEl?.classList.toggle('d-none', !(wallet > 0 && customer && balanceAfter < 0));
    let error = '';
    if (cash > payable) error = 'مبلغ نقدی نمی‌تواند از مبلغ قابل پرداخت بیشتر باشد.';
    else if (wallet > 0 && !customer) error = 'برای پرداخت از کیف پول، انتخاب مشتری الزامی است.';
    if (paymentErrorEl) paymentErrorEl.textContent = error;
    return !error;
  }

  customerSelect?.addEventListener('change', () => updatePaymentUI());
  paymentMethodSelect?.addEventListener('change', () => {
    mixedCashTouched = false;
    updatePaymentUI();
  });
  cashPartInput?.addEventListener('input', () => {
    mixedCashTouched = true;
    const raw = cashPartInput.value;
    cashPartInput.value = formatNumber(parseNumber(raw));
    updatePaymentUI();
  });
  loadInvoiceCustomers();

  function renderCart() {
    if (cartCountEl) cartCountEl.textContent = cart.length;
    let itemDiscount = 0;
    let subtotal = 0;
    cart.forEach(it => {
      const qty = Number(it.quantity || 0);
      itemDiscount += Number(it.discount_per_unit || 0) * qty + Number(it.discount_total || 0);
      subtotal += Math.max(0, Number(it.final_unit_price || 0) * qty - Number(it.discount_total || 0));
    });
    const invoiceDiscount = parseNumber(invoiceDiscountField?.value || '0');
    const invalidInvoiceDiscount = invoiceDiscount > subtotal;
    const payable = Math.max(0, subtotal - invoiceDiscount);
    if (invoiceDiscountError) invoiceDiscountError.classList.toggle('d-none', !invalidInvoiceDiscount);
    if (invoiceDiscountField) invoiceDiscountField.classList.toggle('is-invalid', invalidInvoiceDiscount);

    if (!cart.length) {
      cartEmpty.classList.remove('d-none');
      cartWrap.classList.add('d-none');
      submitBtn.disabled = true;
      if (totalDiscountEl) totalDiscountEl.textContent = '۰ تومان';
      if (totalFinalEl) totalFinalEl.textContent = '۰ تومان';
      updatePaymentUI(0);
      return;
    }

    cartEmpty.classList.add('d-none');
    cartWrap.classList.remove('d-none');
    submitBtn.disabled = invalidInvoiceDiscount;

    cartTbody.innerHTML = cart.map((it, i) => {
      const qty = Number(it.quantity || 0);
      const rowTotal = Math.max(0, Number(it.final_unit_price || 0) * qty - Number(it.discount_total || 0));
      const mode = it.discount_mode || (Number(it.discount_total || 0) > 0 ? 'line' : 'unit');
      return `<tr data-cart-index="${i}">
        <td><input class="form-control form-control-sm" style="min-width:130px" data-cart-field="product_name" aria-label="نام کالا" value="${escapeHtml(it.product_name)}"></td>
        <td><input class="form-control form-control-sm" style="width:78px" type="number" min="1" step="1" data-cart-field="quantity" aria-label="تعداد" value="${qty}"></td>
        <td><input class="form-control form-control-sm" style="width:112px" inputmode="numeric" data-cart-field="db_unit_price" aria-label="قیمت دیتابیس" value="${it.db_unit_price != null ? formatNumber(it.db_unit_price) : ''}" placeholder="-"></td>
        <td><input class="form-control form-control-sm" style="width:120px" inputmode="numeric" data-cart-field="manual_unit_price" aria-label="قیمت فروش" value="${formatNumber(it.manual_unit_price)}"></td>
        <td><div class="d-flex gap-1" style="min-width:165px">
          <select class="form-select form-select-sm" data-cart-field="discount_mode" aria-label="نوع تخفیف" style="max-width:82px">
            <option value="unit" ${mode === 'unit' ? 'selected' : ''}>واحدی</option>
            <option value="line" ${mode === 'line' ? 'selected' : ''}>ردیفی</option>
          </select>
          <input class="form-control form-control-sm" inputmode="numeric" data-cart-field="discount_value" aria-label="مبلغ تخفیف" value="${formatNumber(mode === 'line' ? Number(it.discount_total || 0) : Number(it.discount_per_unit || 0))}">
        </div></td>
        <td><strong data-cart-total>${formatNumber(rowTotal)}</strong></td>
        <td class="text-nowrap">
          ${customItemInputs.length ? `<button type="button" class="btn btn-sm btn-outline-secondary" data-cart-details="${i}" title="ویرایش فیلدهای سفارشی" aria-label="ویرایش فیلدهای ${escapeHtml(it.product_name)}"><i class="bi bi-sliders"></i></button>` : ''}
          <button type="button" class="btn btn-sm btn-outline-danger" aria-label="حذف ${escapeHtml(it.product_name)} از سبد" title="حذف این قلم" onclick="window.__removeFromCart(${i})"><i class="bi bi-x" aria-hidden="true"></i></button>
        </td>
      </tr>`;
    }).join('');

    if (totalDiscountEl) totalDiscountEl.textContent = formatToman(itemDiscount + invoiceDiscount);
    if (totalFinalEl) totalFinalEl.textContent = formatToman(payable);
    updatePaymentUI(payable);
  }

  // Cart table values are invoice-local snapshots; editing them never changes Product
  cartTbody?.addEventListener('change', event => {
    const input = event.target.closest('[data-cart-field]');
    if (!input) return;
    const row = input.closest('[data-cart-index]');
    const index = Number(row?.dataset.cartIndex);
    const item = cart[index];
    if (!item) return;
    const field = input.dataset.cartField;
    if (field === 'product_name') {
      const name = input.value.trim();
      if (!name) { alert('نام کالا نمی‌تواند خالی باشد'); return renderCart(); }
      item.product_name = name;
    } else if (field === 'quantity') {
      const qty = Number.parseInt(input.value, 10);
      if (!Number.isInteger(qty) || qty < 1) { alert('تعداد باید حداقل ۱ باشد'); return renderCart(); }
      item.quantity = qty;
    } else if (field === 'db_unit_price') {
      const value = input.value.trim() ? parseNumber(input.value) : null;
      if (value != null && value < 0) { alert('قیمت دیتابیس نمی‌تواند منفی باشد'); return renderCart(); }
      item.db_unit_price = value;
    } else if (field === 'manual_unit_price') {
      const value = parseNumber(input.value);
      if (value < 0) { alert('قیمت فروش نمی‌تواند منفی باشد'); return renderCart(); }
      item.manual_unit_price = value;
    } else if (field === 'discount_mode') {
      const valueInput = row.querySelector('[data-cart-field="discount_value"]');
      const amount = parseNumber(valueInput?.value || '0');
      item.discount_mode = input.value;
      item.discount_per_unit = input.value === 'unit' ? amount : 0;
      item.discount_total = input.value === 'line' ? amount : 0;
    } else if (field === 'discount_value') {
      const amount = parseNumber(input.value);
      const mode = row.querySelector('[data-cart-field="discount_mode"]')?.value || 'unit';
      if (amount < 0) { alert('تخفیف نمی‌تواند منفی باشد'); return renderCart(); }
      item.discount_mode = mode;
      item.discount_per_unit = mode === 'unit' ? amount : 0;
      item.discount_total = mode === 'line' ? amount : 0;
    }
    if (Number(item.discount_per_unit || 0) > Number(item.manual_unit_price || 0) ||
        Number(item.discount_total || 0) > (Number(item.manual_unit_price || 0) - Number(item.discount_per_unit || 0)) * Number(item.quantity || 0)) {
      alert('مبلغ تخفیف از مبلغ ردیف بیشتر است');
      return renderCart();
    }
    item.final_unit_price = Number(item.manual_unit_price || 0) - Number(item.discount_per_unit || 0);
    saveCart();
    renderCart();
  });

  // Edit arbitrary/custom item columns for a cart row
  const customItemInputs = [...form.querySelectorAll('[data-item-col]')];
  const cartDetailsModalEl = document.getElementById('cart-item-details-modal');
  const cartDetailsFields = document.getElementById('cart-item-details-fields');
  const cartDetailsSave = document.getElementById('cart-item-details-save');
  let editingCartIndex = null;
  window.__editCartItemDetails = function(index) {
    if (!cartDetailsModalEl || !cartDetailsFields || !customItemInputs.length) return;
    editingCartIndex = index;
    const item = cart[index];
    if (!item) return;
    cartDetailsFields.innerHTML = '';
    customItemInputs.forEach(source => {
      const fieldId = source.dataset.itemCol;
      const wrapper = document.createElement('div');
      wrapper.className = 'mb-3';
      const label = document.createElement('label');
      label.className = 'form-label';
      label.textContent = source.closest('.col-md-4')?.querySelector('label')?.textContent?.trim() || source.id;
      const sourceTag = source.tagName.toLowerCase();
      const control = sourceTag === 'select' ? document.createElement('select')
        : (sourceTag === 'textarea' ? document.createElement('textarea') : document.createElement('input'));
      control.className = sourceTag === 'select' ? 'form-select' : 'form-control';
      if (control.tagName === 'SELECT') control.innerHTML = source.innerHTML;
      else if (control.tagName === 'TEXTAREA') control.rows = 2;
      else { control.type = 'text'; control.inputMode = source.inputMode || 'text'; }
      control.required = source.dataset.required === '1';
      control.dataset.editItemCol = fieldId;
      control.value = item.custom_values?.[fieldId] || '';
      wrapper.append(label, control);
      cartDetailsFields.append(wrapper);
    });
    bootstrap.Modal.getOrCreateInstance(cartDetailsModalEl).show();
  };
  cartTbody?.addEventListener('click', event => {
    const button = event.target.closest('[data-cart-details]');
    if (button) window.__editCartItemDetails(Number(button.dataset.cartDetails));
  });
  cartDetailsSave?.addEventListener('click', () => {
    const item = cart[editingCartIndex];
    if (!item) return;
    const invalidField = cartDetailsFields.querySelector(':invalid');
    if (invalidField) { invalidField.focus(); return; }
    const values = {};
    cartDetailsFields.querySelectorAll('[data-edit-item-col]').forEach(el => {
      if (el.value.trim()) values[el.dataset.editItemCol] = el.value.trim();
    });
    item.custom_values = values;
    saveCart();
    bootstrap.Modal.getOrCreateInstance(cartDetailsModalEl).hide();
  });
  if (invoiceDiscountField) {
    invoiceDiscountField.addEventListener('input', () => {
      invoiceDiscountField.value = formatNumber(parseNumber(invoiceDiscountField.value));
      renderCart();
    });
  }

  // clear cart
  const clearBtn = document.getElementById('clear-cart');
  if (clearBtn) {
    clearBtn.addEventListener('click', () => {
      if (!cart.length) return;
      if (!confirm('سبد پاک شود؟')) return;
      cart = [];
      saveCart();
      renderCart();
    });
  }

  function commitCartInputs() {
    for (const row of cartTbody?.querySelectorAll('[data-cart-index]') || []) {
      const item = cart[Number(row.dataset.cartIndex)];
      if (!item) continue;
      const value = field => row.querySelector(`[data-cart-field="${field}"]`)?.value ?? '';
      const name = value('product_name').trim();
      const qty = Number.parseInt(value('quantity'), 10);
      const dbRaw = value('db_unit_price').trim();
      const dbPrice = dbRaw ? parseNumber(dbRaw) : null;
      const manual = parseNumber(value('manual_unit_price'));
      const mode = value('discount_mode') || 'unit';
      const amount = parseNumber(value('discount_value'));
      if (!name || !Number.isInteger(qty) || qty < 1 || manual < 0 || amount < 0 || (dbPrice != null && dbPrice < 0)) {
        alert('نام کالا، تعداد، قیمت یا تخفیف یکی از ردیف‌ها نامعتبر است.');
        return false;
      }
      item.product_name = name;
      item.quantity = qty;
      item.db_unit_price = dbPrice;
      item.manual_unit_price = manual;
      item.discount_mode = mode;
      item.discount_per_unit = mode === 'unit' ? amount : 0;
      item.discount_total = mode === 'line' ? amount : 0;
      if (item.discount_per_unit > manual || item.discount_total > (manual - item.discount_per_unit) * qty) {
        alert(`تخفیف ردیف «${name}» بیشتر از مبلغ آن است.`);
        return false;
      }
      item.final_unit_price = manual - item.discount_per_unit;
    }
    saveCart();
    renderCart();
    return true;
  }

  // Submit choice: Enter always means "save only"; invoice output is explicit
  let submitting = false;
  let pendingPayload = null;
  const savedInvoiceNotice = document.createElement('div');
  savedInvoiceNotice.className = 'alert alert-success mt-3 d-none';
  savedInvoiceNotice.setAttribute('role', 'status');
  form.insertAdjacentElement('afterend', savedInvoiceNotice);
  const submitChoiceEl = document.getElementById('invoice-submit-choice');
  const submitChoiceSummary = document.getElementById('invoice-submit-choice-summary');
  const saveOnlyBtn = document.getElementById('invoice-save-only');
  const saveAndPrintBtn = document.getElementById('invoice-save-and-print');
  const submitChoiceModal = submitChoiceEl && window.bootstrap
    ? bootstrap.Modal.getOrCreateInstance(submitChoiceEl) : null;

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    if (submitting) return;

    if (dtEditor && !dtEditor.classList.contains('d-none') && dtInput.value) {
      customDatetime = window.JalaliDatePicker?.tehranLocalToISO(dtInput.value) || new Date(dtInput.value).toISOString();
      datetimeEdited = true;
    }
    if (!cart.length) return alert('سبد خالی است');
    if (!commitCartInputs()) return;
    const currentSubtotal = cart.reduce((sum, it) => sum + Math.max(0, Number(it.final_unit_price || 0) * Number(it.quantity || 0) - Number(it.discount_total || 0)), 0);
    if (parseNumber(invoiceDiscountField?.value || '0') > currentSubtotal) {
      return alert('تخفیف کل فاکتور نمی‌تواند از مبلغ سبد بیشتر باشد.');
    }
    const invoiceDiscountAmount = parseNumber(invoiceDiscountField?.value || '0');
    const payableAmount = Math.max(0, currentSubtotal - invoiceDiscountAmount);
    if (!updatePaymentUI(payableAmount)) return alert(paymentErrorEl?.textContent || 'اطلاعات پرداخت نامعتبر است.');

    const saleValues = {};
    form.querySelectorAll('[data-sale-col]').forEach(el => {
      const v = el.value.trim();
      if (v) saleValues[el.dataset.saleCol] = v;
    });
    pendingPayload = {
      source: KIND,
      customer_id: customerSelect?.value || null,
      payment_method: paymentMethodSelect?.value || 'cash',
      cash_paid: paymentValues.cash,
      wallet_paid: paymentValues.wallet,
      sale_values: saleValues,
      items: cart.map(it => ({
        product_id: it.product_id,
        product_name: it.product_name,
        quantity: it.quantity,
        db_unit_price: it.db_unit_price,
        manual_unit_price: it.manual_unit_price,
        discount_per_unit: it.discount_per_unit,
        discount_total: Number(it.discount_total || 0),
        custom_values: it.custom_values || {},
      })),
      invoice_discount_amount: invoiceDiscountAmount,
      datetime_edited: datetimeEdited,
    };
    if (datetimeEdited && customDatetime) pendingPayload.created_at = customDatetime;

    const paymentSummary = `نقدی: ${formatNumber(paymentValues.cash)} تومان، کیف پول: ${formatNumber(paymentValues.wallet)} تومان`;
    const debtSummary = paymentValues.wallet > 0 && paymentValues.balanceAfter < 0
      ? ` · هشدار: موجودی کیف پول پس از خرید منفی می‌شود.` : '';
    if (submitChoiceSummary) {
      submitChoiceSummary.textContent = `فاکتور ${cart.length} قلمی · مبلغ ${formatNumber(payableAmount)} تومان · ${paymentSummary}${debtSummary}`;
    }
    if (!submitChoiceModal) {
      // Accessible fallback if the Bootstrap modal script is unavailable
      const saveOnly = window.confirm('فقط ثبت شود؟ با تأیید (Enter) فقط ثبت انجام می‌شود؛ برای صدور فاکتور، لغو را بزنید.');
      sendInvoice(!saveOnly);
      return;
    }
    submitChoiceModal.show();
    // Focus the default action; Enter is also explicitly routed to this action below
    window.setTimeout(() => saveOnlyBtn?.focus(), 80);
  });

  async function sendInvoice(issueInvoice) {
    if (!pendingPayload || submitting) return;
    const payload = pendingPayload;
    const invoiceWindow = issueInvoice ? window.open('about:blank', '_blank') : null;
    const origHTML = submitBtn.innerHTML;
    submitting = true;
    submitBtn.disabled = true;
    submitBtn.innerHTML = '<span class="spinner-border spinner-border-sm"></span> در حال ثبت...';
    saveOnlyBtn && (saveOnlyBtn.disabled = true);
    saveAndPrintBtn && (saveAndPrintBtn.disabled = true);
    try {
      const res = await fetch('/api/sale/invoice', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': CSRF},
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        let err = 'خطا در ثبت';
        try { const j = await res.json(); err = j.detail || err; } catch {}
        throw new Error(err);
      }
      const data = await res.json();
      if (paymentValues.wallet > 0 && customerSelect?.value && data.wallet_balance_after != null) {
        const chosenCustomer = customersById.get(String(customerSelect.value));
        if (chosenCustomer) chosenCustomer.balance = Number(data.wallet_balance_after);
      }
      cart = [];
      saveCart();
      if (invoiceDiscountField) invoiceDiscountField.value = '0';
      pendingPayload = null;
      renderCart();
      savedInvoiceNotice.replaceChildren();
      savedInvoiceNotice.append(document.createTextNode(`فاکتور شماره ${data.sale_id} با موفقیت ثبت شد. `));
      const editLink = document.createElement('a');
      editLink.href = `/sales/${data.sale_id}`;
      editLink.target = '_blank';
      editLink.rel = 'noopener';
      editLink.textContent = 'مشاهده و ویرایش فاکتور';
      savedInvoiceNotice.append(editLink);
      savedInvoiceNotice.classList.remove('d-none');
      if (issueInvoice) {
        if (invoiceWindow) invoiceWindow.location.href = data.invoice_url;
        else window.location.href = data.invoice_url;
      }
      if (submitChoiceModal) submitChoiceModal.hide();
      if (data.wallet_warning) {
        alert(`فاکتور ثبت شد. موجودی کیف پول «${data.wallet_customer || 'مشتری'}» منفی شد و به ${formatNumber(Math.abs(Number(data.wallet_balance_after || 0)))} تومان بدهی رسید. ادمین باید صحت این بدهی را بررسی کند.`);
      }
      if (Array.isArray(data.stock_warnings) && data.stock_warnings.length) {
        const details = data.stock_warnings.map(w =>
          `«${w.product_name}»: موجودی ${formatNumber(w.previous_stock)}، فروش ${formatNumber(w.sold_quantity)}، موجودی نهایی ${formatNumber(w.new_stock)}`
        ).join('\n');
        alert('فاکتور ثبت شد، اما موجودی برخی کالاها منفی شد:\n' + details);
      }
    } catch (err) {
      if (invoiceWindow) invoiceWindow.close();
      alert('خطا: ' + err.message);
    } finally {
      renderCart();
      submitBtn.innerHTML = origHTML;
      submitting = false;
      if (saveOnlyBtn) saveOnlyBtn.disabled = false;
      if (saveAndPrintBtn) saveAndPrintBtn.disabled = false;
    }
  }
  saveOnlyBtn?.addEventListener('click', () => sendInvoice(false));
  saveAndPrintBtn?.addEventListener('click', () => sendInvoice(true));
  submitChoiceEl?.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      event.stopPropagation();
      saveOnlyBtn?.click();
    }
  });

  renderCart();
})();