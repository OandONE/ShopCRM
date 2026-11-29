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
  let saving = false;

  const digits = value => String(value ?? '').replace(/[۰-۹٠-٩]/g, ch => {
    const fa = '۰۱۲۳۴۵۶۷۸۹';
    const ar = '٠١٢٣٤٥٦٧٨٩';
    const index = fa.indexOf(ch);
    return String(index >= 0 ? index : ar.indexOf(ch));
  });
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
