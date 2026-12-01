/* ShopCRM - invoice-local editing for an existing sale */
(() => {
  'use strict';
  const form = document.getElementById('sale-edit-form');
  if (!form) return;
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  const tableBody = form.querySelector('#sale-edit-table tbody');
  const discountInput = form.querySelector('#sale-edit-invoice-discount');
  const discountError = form.querySelector('#sale-edit-discount-error');
  const totalDiscountEl = form.querySelector('#sale-edit-total-discount');
  const totalFinalEl = form.querySelector('#sale-edit-total-final');
  const messageEl = form.querySelector('#sale-edit-message');
  const saveButton = form.querySelector('#save-sale-edit');
  const customerSearch = form.querySelector('#sale-edit-customer-search');
  const customerIdInput = form.querySelector('#sale-edit-customer-id');
  const customerOptions = form.querySelector('#sale-edit-customer-options');
  const customerClear = form.querySelector('#sale-edit-customer-clear');
  let saving = false;
  let customers = [];
  let activeCustomerButtons = [];
  let suppressCustomerFocusOpen = false;

  const digits = value => String(value ?? '').replace(/[۰-۹٠-٩]/g, ch => {
    const fa = '۰۱۲۳۴۵۶۷۸۹';
    const ar = '٠١٢٣٤٥٦٧٨٩';
    const index = fa.indexOf(ch);
    return String(index >= 0 ? index : ar.indexOf(ch));
  });
  function normalizeCustomerSearch(value) {
    return digits(String(value || '').normalize('NFKC').toLocaleLowerCase('fa'))
      .replace(/[\s\u200c\u200e\u200f\u202a-\u202e]/g, '');
  }

  function hideCustomerOptions() {
    customerOptions?.classList.add('d-none');
    customerSearch?.setAttribute('aria-expanded', 'false');
    customerSearch?.removeAttribute('aria-activedescendant');
  }

  function renderCustomerOptions(query = '') {
    if (!customerOptions) return;
    customerOptions.replaceChildren();
    activeCustomerButtons = [];
    const normalized = normalizeCustomerSearch(query);
    const matches = customers.filter(customer =>
      !normalized || normalizeCustomerSearch(customer.full_name).includes(normalized) ||
      normalizeCustomerSearch(customer.phone).includes(normalized)
    ).slice(0, 60);

    if (!matches.length) {
      const empty = document.createElement('div');
      empty.className = 'small text-body-secondary p-2';
      empty.textContent = 'مشتری‌ای با این نام یا شماره پیدا نشد.';
      customerOptions.append(empty);
      return;
    }

    matches.forEach(customer => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'dropdown-item sale-customer-option d-flex justify-content-between align-items-center gap-2 py-2';
      button.setAttribute('role', 'option');
      button.dataset.customerId = String(customer.id);
      const details = document.createElement('span');
      details.className = 'd-flex flex-column text-truncate';
      const name = document.createElement('span');
      name.className = 'fw-semibold text-truncate';
      name.textContent = customer.full_name || 'بدون نام';
      const phone = document.createElement('span');
      phone.className = 'small text-body-secondary';
      phone.textContent = customer.phone || 'شماره ثبت نشده';
      details.append(name, phone);
      const balance = document.createElement('span');
      balance.className = 'small text-body-secondary text-nowrap';
      const amount = Number(customer.balance || 0);
      balance.textContent = `${amount < 0 ? 'بدهی' : 'موجودی'}: ${Math.abs(amount).toLocaleString('fa-IR')} تومان`;
      button.append(details, balance);
      button.addEventListener('click', () => {
        customerIdInput.value = String(customer.id);
        customerSearch.value = `${customer.full_name || ''}${customer.phone ? ' · ' + customer.phone : ''}`;
        customerClear?.classList.remove('d-none');
        hideCustomerOptions();
        suppressCustomerFocusOpen = true;
        customerSearch?.focus();
      });
      button.addEventListener('keydown', event => {
        const index = activeCustomerButtons.indexOf(button);
        if (event.key === 'ArrowDown') {
          event.preventDefault();
          activeCustomerButtons[Math.min(index + 1, activeCustomerButtons.length - 1)]?.focus();
        } else if (event.key === 'ArrowUp') {
          event.preventDefault();
          if (index <= 0) customerSearch?.focus();
          else activeCustomerButtons[index - 1]?.focus();
        } else if (event.key === 'Escape') {
          event.preventDefault();
          hideCustomerOptions();
          suppressCustomerFocusOpen = true;
          customerSearch?.focus();
        }
      });
      activeCustomerButtons.push(button);
      customerOptions.append(button);
    });

    if (customers.filter(customer => !normalized || normalizeCustomerSearch(customer.full_name).includes(normalized) || normalizeCustomerSearch(customer.phone).includes(normalized)).length > 60) {
      const hint = document.createElement('div');
      hint.className = 'small text-body-secondary p-2';
      hint.textContent = 'بیش از ۶۰ نتیجه پیدا شد؛ جستجو را دقیق‌تر کنید.';
      customerOptions.append(hint);
    }
  }

  function showCustomerOptions() {
    customerOptions?.classList.remove('d-none');
    customerSearch?.setAttribute('aria-expanded', 'true');
  }

  async function loadCustomers() {
    if (!customerSearch || !customerIdInput) return;
    try {
      const response = await fetch('/api/customers/options');
      if (!response.ok) throw new Error('فهرست مشتری‌ها بارگذاری نشد');
      customers = await response.json();
      if (document.activeElement === customerSearch && !customerOptions?.classList.contains('d-none')) {
        renderCustomerOptions(customerIdInput.value ? '' : customerSearch.value);
      }
    } catch (error) {
      // Keep the current customer ID intact if the search list cannot be loaded.
      showMessage('فهرست مشتری‌ها بارگذاری نشد؛ برای تغییر اتصال، بارگذاری صفحه را دوباره امتحان کنید.', 'warning');
    }
  }

  customerSearch?.addEventListener('focus', () => {
    if (suppressCustomerFocusOpen) {
      suppressCustomerFocusOpen = false;
      return;
    }
    if (customerIdInput?.value) customerSearch.select();
    renderCustomerOptions(customerIdInput?.value ? '' : customerSearch.value);
    showCustomerOptions();
  });
  customerSearch?.addEventListener('input', () => {
    if (customerIdInput) customerIdInput.value = '';
    customerClear?.classList.toggle('d-none', !customerSearch.value.trim());
    renderCustomerOptions(customerSearch.value);
    showCustomerOptions();
  });
  customerSearch?.addEventListener('keydown', event => {
    if (event.key === 'Escape') hideCustomerOptions();
    if (event.key === 'ArrowDown' && activeCustomerButtons.length) {
      event.preventDefault();
      activeCustomerButtons[0].focus();
    }
  });
  customerClear?.addEventListener('click', () => {
    if (customerIdInput) customerIdInput.value = '';
    if (customerSearch) customerSearch.value = '';
    customerClear.classList.add('d-none');
    hideCustomerOptions();
    suppressCustomerFocusOpen = true;
    customerSearch?.focus();
  });
  document.addEventListener('click', event => {
    if (event.target instanceof Node && !form.querySelector('#sale-edit-customer-picker')?.contains(event.target)) {
      hideCustomerOptions();
    }
  });
  loadCustomers();

  const number = value => {
    const raw = digits(value).replace(/[\s,٬،]/g, '').replace(/[^0-9-]/g, '');
    const n = Number.parseInt(raw, 10);
    return Number.isFinite(n) ? n : 0;
  };
  const format = value => Number(value || 0).toLocaleString('en-US');
  const toman = value => `${format(value)} تومان`;

  function calculate() {
    let subtotal = 0;
    let discountTotal = 0;
    let totalQty = 0;
    const rows = [...tableBody.querySelectorAll('[data-sale-item-row]')];
    const lineAmounts = [];
    rows.forEach(row => {
      const qty = number(row.querySelector('[data-item-field="quantity"]')?.value);
      const price = number(row.querySelector('[data-item-field="manual_unit_price"]')?.value);
      const unitDiscount = number(row.querySelector('[data-item-field="discount_per_unit"]')?.value);
      const lineDiscount = number(row.querySelector('[data-item-field="discount_total"]')?.value);
      const rowAmount = Math.max(0, (price - unitDiscount) * Math.max(0, qty) - lineDiscount);
      lineAmounts.push(rowAmount);
      subtotal += rowAmount;
      discountTotal += Math.max(0, unitDiscount * Math.max(0, qty)) + Math.max(0, lineDiscount);
      totalQty += Math.max(0, qty);
    });
    const invoiceDiscount = Math.max(0, number(discountInput?.value));
    const invalid = invoiceDiscount > subtotal;
    const allocations = rows.map(() => 0);
    if (!invalid && invoiceDiscount && subtotal) {
      const remainders = [];
      lineAmounts.forEach((amount, index) => {
        const numerator = invoiceDiscount * amount;
        allocations[index] = Math.floor(numerator / subtotal);
        remainders.push([numerator % subtotal, index]);
      });
      const leftover = invoiceDiscount - allocations.reduce((sum, value) => sum + value, 0);
      remainders.sort((a, b) => b[0] - a[0] || b[1] - a[1]);
      remainders.slice(0, leftover).forEach((entry) => { allocations[entry[1]] += 1; });
    }
    rows.forEach((row, index) => {
      const output = row.querySelector('[data-line-total]');
      if (output) output.textContent = format(Math.max(0, lineAmounts[index] - allocations[index]));
    });
    discountError?.classList.toggle('d-none', !invalid);
    discountInput?.classList.toggle('is-invalid', invalid);
    if (totalDiscountEl) totalDiscountEl.textContent = toman(discountTotal + invoiceDiscount);
    if (totalFinalEl) totalFinalEl.textContent = toman(Math.max(0, subtotal - invoiceDiscount));
    return {subtotal, discountTotal, invoiceDiscount, payable: Math.max(0, subtotal - invoiceDiscount), invalid, totalQty};
  }

  tableBody?.addEventListener('input', event => {
    if (event.target.matches('[data-item-field="quantity"], [data-item-field="manual_unit_price"], [data-item-field="discount_per_unit"], [data-item-field="discount_total"]')) {
      calculate();
    }
  });
  discountInput?.addEventListener('input', () => calculate());

  tableBody?.addEventListener('click', event => {
    const remove = event.target.closest('[data-remove-item]');
    if (!remove) return;
    const rows = tableBody.querySelectorAll('[data-sale-item-row]');
    if (rows.length <= 1) {
      showMessage('فاکتور باید حداقل یک قلم داشته باشد.', 'warning');
      return;
    }
    if (!window.confirm('این قلم از فاکتور حذف شود؟ موجودی آن پس از ذخیره به انبار برمی‌گردد.')) return;
    remove.closest('[data-sale-item-row]')?.remove();
    calculate();
  });

  function showMessage(text, kind = 'danger') {
    if (!messageEl) return;
    messageEl.className = `alert alert-${kind}`;
    messageEl.textContent = text;
    messageEl.classList.remove('d-none');
  }

  function buildPayload() {
    const saleValues = {};
    form.querySelectorAll('[data-sale-col]').forEach(el => {
      saleValues[el.dataset.saleCol] = el.value.trim();
    });
    const items = [...tableBody.querySelectorAll('[data-sale-item-row]')].map(row => {
      const get = field => row.querySelector(`[data-item-field="${field}"]`)?.value ?? '';
      const customValues = {};
      row.querySelectorAll('[data-item-custom]').forEach(el => {
        customValues[el.dataset.itemCustom] = el.value.trim();
      });
      return {
        item_id: Number(row.dataset.itemId),
        product_name: get('product_name').trim(),
        quantity: number(get('quantity')),
        db_unit_price: get('db_unit_price').trim() === '' ? null : number(get('db_unit_price')),
        manual_unit_price: number(get('manual_unit_price')),
        discount_per_unit: number(get('discount_per_unit')),
        discount_total: number(get('discount_total')),
        custom_values: customValues,
      };
    });
    return {
      sale_values: saleValues,
      items,
      customer_id: customerIdInput?.value ? Number(customerIdInput.value) : null,
      invoice_discount_amount: Math.max(0, number(discountInput?.value)),
    };
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (saving) return;
    if (!form.reportValidity()) return;
    const totals = calculate();
    if (totals.invalid) {
      showMessage('تخفیف کل فاکتور نمی‌تواند از مبلغ اقلام بیشتر باشد.');
      return;
    }
    if (customerSearch?.value.trim() && !customerIdInput?.value) {
      showMessage('مشتری را از فهرست پیشنهادها انتخاب کنید یا متن جستجو را پاک کنید تا فاکتور بدون مشتری بماند.');
      customerSearch.focus();
      return;
    }
    const payload = buildPayload();
    if (!payload.items.length) {
      showMessage('فاکتور باید حداقل یک قلم داشته باشد.');
      return;
    }
    for (const item of payload.items) {
      if (item.quantity < 1 || item.manual_unit_price < 0 || item.discount_per_unit < 0 || item.discount_total < 0) {
        showMessage('تعداد، قیمت یا تخفیف یکی از اقلام نامعتبر است.');
        return;
      }
      if (item.discount_per_unit > item.manual_unit_price || item.discount_total > (item.manual_unit_price - item.discount_per_unit) * item.quantity) {
        showMessage(`تخفیف ردیف «${item.product_name}» بیشتر از مبلغ آن است.`);
        return;
      }
    }

    saving = true;
    saveButton.disabled = true;
    const original = saveButton.innerHTML;
    saveButton.innerHTML = '<span class="spinner-border spinner-border-sm"></span> در حال ذخیره...';
    messageEl?.classList.add('d-none');
    try {
      const response = await fetch(`/api/sales/${form.dataset.saleId}/edit`, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
        body: JSON.stringify(payload),
      });
      if (!response.ok) {
        let detail = 'ذخیره تغییرات انجام نشد.';
        try { const data = await response.json(); detail = data.detail || detail; } catch {}
        throw new Error(detail);
      }
      const data = await response.json();
      showMessage('تغییرات فاکتور با موفقیت ذخیره شد؛ در حال بازگشت به فاکتور...', 'success');
      window.location.href = data.redirect || `/sales/${form.dataset.saleId}`;
    } catch (error) {
      showMessage(error.message || 'خطای نامشخص هنگام ذخیره فاکتور.');
    } finally {
      saving = false;
      saveButton.disabled = false;
      saveButton.innerHTML = original;
    }
  });

  // Render the calculated totals immediately on page load
  calculate();
})();
