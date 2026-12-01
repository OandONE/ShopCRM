/* Offline Jalali date/date-time picker for ShopCRM
 * Keeps the original input (and its Gregorian value/name/id) for existing API code
 */
(() => {
  'use strict';

  const monthNames = ['فروردین', 'اردیبهشت', 'خرداد', 'تیر', 'مرداد', 'شهریور', 'مهر', 'آبان', 'آذر', 'دی', 'بهمن', 'اسفند'];
  const weekDays = ['ش', 'ی', 'د', 'س', 'چ', 'پ', 'ج'];
  const faDigits = '۰۱۲۳۴۵۶۷۸۹';
  let sequence = 0;
  const instances = new WeakMap();
  const div = (a, b) => Math.floor(a / b);
  const mod = (a, b) => a - Math.floor(a / b) * b;
  const toFa = value => String(value).replace(/[0-9]/g, digit => faDigits[Number(digit)]);
  const toEn = value => String(value || '').replace(/[۰-۹٠-٩]/g, ch => {
    const fa = '۰۱۲۳۴۵۶۷۸۹';
    const ar = '٠١٢٣٤٥٦٧٨٩';
    const index = fa.indexOf(ch);
    return String(index >= 0 ? index : ar.indexOf(ch));
  });
  const pad = value => String(value).padStart(2, '0');

  // Gregorian/Jalali conversion based on the 33-year Jalali calendar cycle
  function gregorianToJalali(gy, gm, gd) {
    const gdm = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334];
    const gy2 = gm > 2 ? gy + 1 : gy;
    let days = 355666 + 365 * gy + div(gy2 + 3, 4) - div(gy2 + 99, 100) + div(gy2 + 399, 400) + gd + gdm[gm - 1];
    let jy = -1595 + 33 * div(days, 12053);
    days %= 12053;
    jy += 4 * div(days, 1461);
    days %= 1461;
    if (days > 365) {
      jy += div(days - 1, 365);
      days = (days - 1) % 365;
    }
    let jm, jd;
    if (days < 186) {
      jm = 1 + div(days, 31);
      jd = 1 + mod(days, 31);
    } else {
      jm = 7 + div(days - 186, 30);
      jd = 1 + mod(days - 186, 30);
    }
    return { jy, jm, jd };
  }

  function jalaliToGregorian(jy, jm, jd) {
    jy += 1595;
    let days = -355668 + 365 * jy + div(jy, 33) * 8 + div(mod(jy, 33) + 3, 4) + jd;
    days += jm < 7 ? (jm - 1) * 31 : (jm - 7) * 30 + 186;
    let gy = 400 * div(days, 146097);
    days %= 146097;
    if (days > 36524) {
      gy += 100 * div(--days, 36524);
      days %= 36524;
      if (days >= 365) days++;
    }
    gy += 4 * div(days, 1461);
    days %= 1461;
    if (days > 365) {
      gy += div(days - 1, 365);
      days = (days - 1) % 365;
    }
    let gd = days + 1;
    const leap = (gy % 4 === 0 && gy % 100 !== 0) || gy % 400 === 0;
    const monthDays = [0, 31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    let gm = 1;
    while (gm <= 12 && gd > monthDays[gm]) {
      gd -= monthDays[gm];
      gm++;
    }
    return { gy, gm, gd };
  }

  function jalaliMonthLength(year, month) {
    if (month <= 6) return 31;
    if (month <= 11) return 30;
    const start = jalaliToGregorian(year, 1, 1);
    const next = jalaliToGregorian(year + 1, 1, 1);
    const startMs = Date.UTC(start.gy, start.gm - 1, start.gd);
    const nextMs = Date.UTC(next.gy, next.gm - 1, next.gd);
    return Math.round((nextMs - startMs) / 86400000) === 366 ? 30 : 29;
  }

  function parseValue(value, kind) {
    const text = toEn(value).trim();
    const match = kind === 'datetime'
      ? text.match(/^(\d{4})-(\d{1,2})-(\d{1,2})T(\d{1,2}):(\d{2})$/)
      : text.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
    if (!match) return null;
    return {
      gy: Number(match[1]), gm: Number(match[2]), gd: Number(match[3]),
      hour: kind === 'datetime' ? Number(match[4]) : 0,
      minute: kind === 'datetime' ? Number(match[5]) : 0,
    };
  }

  function currentParts() {
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Tehran', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
    }).formatToParts(new Date()).map(part => [part.type, part.value]));
    return { gy: Number(parts.year), gm: Number(parts.month), gd: Number(parts.day), hour: Number(parts.hour), minute: Number(parts.minute) };
  }

  function toTehranLocalValue(iso) {
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return '';
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Tehran', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
    }).formatToParts(date).map(part => [part.type, part.value]));
    return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
  }

  function tehranLocalToISO(value) {
    const match = toEn(value).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/);
    if (!match) return '';
    const wallTime = Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]), Number(match[4]), Number(match[5]));
    const offsetAt = timestamp => {
      const parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Tehran', year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
      }).formatToParts(new Date(timestamp)).map(part => [part.type, part.value]));
      const displayedAsUtc = Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day), Number(parts.hour), Number(parts.minute));
      return displayedAsUtc - timestamp;
    };
    let instant = wallTime - offsetAt(wallTime);
    instant = wallTime - offsetAt(instant);
    return new Date(instant).toISOString();
  }

  function serialize(parts, kind) {
    const date = `${parts.gy}-${pad(parts.gm)}-${pad(parts.gd)}`;
    return kind === 'datetime' ? `${date}T${pad(parts.hour)}:${pad(parts.minute)}` : date;
  }

  function formatDisplay(value, kind) {
    const gregorian = parseValue(value, kind);
    if (!gregorian) return '';
    const jalali = gregorianToJalali(gregorian.gy, gregorian.gm, gregorian.gd);
    const date = `${jalali.jy}/${pad(jalali.jm)}/${pad(jalali.jd)}`;
    return kind === 'datetime' ? `${toFa(date)}  ·  ${toFa(`${pad(gregorian.hour)}:${pad(gregorian.minute)}`)}` : toFa(date);
  }

  function dispatchValueEvents(input) {
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function attach(input) {
    if (!(input instanceof HTMLInputElement) || instances.has(input)) return input;
    const kind = input.type === 'datetime-local' ? 'datetime' : input.type === 'date' ? 'date' : null;
    if (!kind) return input;

    const originalType = input.type;
    const originalId = input.id;
    const originalName = input.name;
    const originalClass = input.className;
    const wasRequired = input.required;
    const wrapper = document.createElement('div');
    wrapper.className = 'jalali-date-control';
    input.parentNode.insertBefore(wrapper, input);
    wrapper.appendChild(input);

    input.type = 'hidden';
    input.required = false;
    input.dataset.jalaliOriginalType = originalType;

    const visibleId = originalId ? `${originalId}-jalali` : `jalali-date-${++sequence}`;
    const group = document.createElement('div');
    group.className = 'input-group jalali-date-group';

    const display = document.createElement('input');
    display.type = 'text';
    display.id = visibleId;
    display.className = `${originalClass || 'form-control'} jalali-date-display`;
    if (!display.classList.contains('form-control')) display.classList.add('form-control');
    display.readOnly = true;
    display.autocomplete = 'off';
    display.placeholder = kind === 'datetime' ? 'انتخاب تاریخ و ساعت شمسی' : 'انتخاب تاریخ شمسی';
    display.setAttribute('aria-haspopup', 'dialog');
    display.setAttribute('aria-expanded', 'false');
    if (wasRequired) display.setAttribute('aria-required', 'true');

    const trigger = document.createElement('button');
    trigger.type = 'button';
    trigger.className = 'btn btn-outline-secondary jalali-date-trigger';
    trigger.innerHTML = '<i class="bi bi-calendar3" aria-hidden="true"></i>';
    trigger.setAttribute('aria-label', 'باز کردن تقویم شمسی');
    trigger.title = 'انتخاب تاریخ شمسی';

    group.append(display, trigger);
    wrapper.append(group);

    const panel = document.createElement('div');
    panel.className = 'jalali-date-panel';
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-label', 'تقویم شمسی');
    wrapper.append(panel);

    const labelScope = wrapper.parentElement;
    if (originalId && labelScope) {
      labelScope.querySelectorAll(`label[for="${CSS.escape(originalId)}"]`).forEach(label => label.htmlFor = visibleId);
    }
    if (labelScope) {
      const label = [...labelScope.children].find(child => child.tagName === 'LABEL' && !child.htmlFor);
      if (label) label.htmlFor = visibleId;
    }

    const state = { kind, input, display, trigger, panel, wrapper, viewYear: 0, viewMonth: 0, selected: null, time: '12:00' };
    instances.set(input, state);

    function updateDisplay() {
      display.value = formatDisplay(input.value, kind);
      display.classList.toggle('is-empty', !input.value);
    }

    function setValue(gregorianParts, emit = true) {
      input.value = serialize(gregorianParts, kind);
      updateDisplay();
      if (emit) dispatchValueEvents(input);
    }

    function initializeView() {
      const current = parseValue(input.value, kind) || currentParts();
      const jalali = gregorianToJalali(current.gy, current.gm, current.gd);
      state.viewYear = jalali.jy;
      state.viewMonth = jalali.jm;
      state.selected = jalali;
      state.time = `${pad(current.hour || 0)}:${pad(current.minute || 0)}`;
    }

    function moveMonth(delta) {
      state.viewMonth += delta;
      if (state.viewMonth < 1) { state.viewMonth = 12; state.viewYear--; }
      if (state.viewMonth > 12) { state.viewMonth = 1; state.viewYear++; }
      render();
    }

    function render() {
      const selected = state.selected;
      const title = `${monthNames[state.viewMonth - 1]} ${toFa(state.viewYear)}`;
      let daysHtml = weekDays.map(day => `<div class="jalali-weekday">${day}</div>`).join('');
      const first = jalaliToGregorian(state.viewYear, state.viewMonth, 1);
      const offset = (new Date(first.gy, first.gm - 1, first.gd).getDay() + 1) % 7;
      for (let i = 0; i < offset; i++) daysHtml += '<span class="jalali-calendar-empty"></span>';
      const total = jalaliMonthLength(state.viewYear, state.viewMonth);
      for (let day = 1; day <= total; day++) {
        const isSelected = selected && selected.jy === state.viewYear && selected.jm === state.viewMonth && selected.jd === day;
        const now = currentParts();
        const todayJ = gregorianToJalali(now.gy, now.gm, now.gd);
        const isToday = todayJ.jy === state.viewYear && todayJ.jm === state.viewMonth && todayJ.jd === day;
        daysHtml += `<button type="button" class="jalali-day${isSelected ? ' is-selected' : ''}${isToday ? ' is-today' : ''}" data-day="${day}" aria-pressed="${Boolean(isSelected)}">${toFa(day)}</button>`;
      }

      const timeHtml = kind === 'datetime'
        ? `<div class="jalali-time-row"><label for="${visibleId}-time">ساعت</label><input id="${visibleId}-time" class="form-control form-control-sm jalali-time-input" type="time" value="${state.time}"></div>`
        : '';
      const clearHtml = wasRequired ? '' : '<button type="button" class="btn btn-sm btn-outline-secondary jalali-clear">پاک کردن</button>';
      panel.innerHTML = `
        <div class="jalali-calendar-head">
          <button type="button" class="btn btn-sm btn-light jalali-prev" aria-label="ماه قبل"><i class="bi bi-chevron-right"></i></button>
          <strong>${title}</strong>
          <button type="button" class="btn btn-sm btn-light jalali-next" aria-label="ماه بعد"><i class="bi bi-chevron-left"></i></button>
        </div>
        <div class="jalali-calendar-grid">${daysHtml}</div>
        ${timeHtml}
        <div class="jalali-calendar-footer"><button type="button" class="btn btn-sm btn-outline-primary jalali-today">امروز</button>${clearHtml}<button type="button" class="btn btn-sm btn-primary jalali-done">تأیید</button></div>`;

      panel.querySelector('.jalali-prev').addEventListener('click', () => moveMonth(-1));
      panel.querySelector('.jalali-next').addEventListener('click', () => moveMonth(1));
      panel.querySelectorAll('[data-day]').forEach(button => button.addEventListener('click', () => {
        state.selected = { jy: state.viewYear, jm: state.viewMonth, jd: Number(button.dataset.day) };
        if (kind === 'date') commitAndClose();
        else render();
      }));
      panel.querySelector('.jalali-today').addEventListener('click', () => {
        const now = currentParts();
        const today = gregorianToJalali(now.gy, now.gm, now.gd);
        state.viewYear = today.jy; state.viewMonth = today.jm; state.selected = today;
        if (kind === 'datetime') state.time = `${pad(now.hour)}:${pad(now.minute)}`;
        if (kind === 'date') commitAndClose(); else render();
      });
      panel.querySelector('.jalali-clear')?.addEventListener('click', () => {
        input.value = ''; updateDisplay(); dispatchValueEvents(input); close();
      });
      panel.querySelector('.jalali-done').addEventListener('click', commitAndClose);
      const timeInput = panel.querySelector('.jalali-time-input');
      if (timeInput) timeInput.addEventListener('input', () => { state.time = timeInput.value || '00:00'; });
    }

    function commitAndClose() {
      if (!state.selected) return;
      const gregorian = jalaliToGregorian(state.selected.jy, state.selected.jm, state.selected.jd);
      const [hour, minute] = state.time.split(':').map(Number);
      setValue({ ...gregorian, hour: hour || 0, minute: minute || 0 });
      close();
    }

    function open() {
      initializeView();
      render();
      panel.classList.add('is-open');
      display.setAttribute('aria-expanded', 'true');
    }

    function close() {
      panel.classList.remove('is-open');
      display.setAttribute('aria-expanded', 'false');
    }

    display.addEventListener('click', open);
    display.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); open(); } });
    trigger.addEventListener('click', () => panel.classList.contains('is-open') ? close() : open());
    input.addEventListener('input', updateDisplay);
    input.addEventListener('change', updateDisplay);
    updateDisplay();

    document.addEventListener('pointerdown', event => {
      if (!wrapper.contains(event.target)) close();
    });
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && panel.classList.contains('is-open')) {
        close(); display.focus();
      }
    });
    return input;
  }

  function refresh(input) {
    const state = instances.get(input);
    if (state) state.display.value = formatDisplay(input.value, state.kind);
  }

  function refreshAll(root = document) {
    root.querySelectorAll('input[data-jalali-original-type]').forEach(input => refresh(input));
  }

  function getDisplayInput(input) {
    return instances.get(input)?.display || input;
  }

  function initialize(root = document) {
    root.querySelectorAll('input[type="date"], input[type="datetime-local"]').forEach(attach);
  }

  window.JalaliDatePicker = { attach, refresh, refreshAll, getDisplayInput, initialize, gregorianToJalali, jalaliToGregorian, toTehranLocalValue, tehranLocalToISO, toFa, toEn };
  initialize();
})();
