/* ═══════════════════ DARK чат — клиент ═══════════════════ */
'use strict';

const API = ''; // тот же origin; для раздельного хостинга укажите, например, 'http://localhost:8000'

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const LS = {
  model: 'dark.model',
  preset: 'dark.preset',
  useMemory: 'dark.useMemory',
  strictModel: 'dark.strictModel',
  autoSpeak: 'dark.autoSpeak',
  lastSession: 'dark.lastSession',
  accessCode: 'dark.accessCode',
  userName: 'dark.userName',
  session: 'dark.session', // вход этого устройства после кода из Telegram
};

const state = {
  sessions: [],
  currentId: null,
  currentTitle: 'Новый чат',
  presets: [],
  models: [],
  defaultModel: '',
  ollamaOnline: false,
  categories: {},
  memory: [],
  memEditingId: null,
  memSourceMessageId: null,
  presetEditingId: null,
  controller: null,
};

const el = {
  sidebar: $('#sidebar'),
  backdrop: $('#sidebarBackdrop'),
  sessionList: $('#sessionList'),
  sessionSearch: $('#sessionSearch'),
  messages: $('#messages'),
  input: $('#input'),
  sendBtn: $('#sendBtn'),
  stopBtn: $('#stopBtn'),
  modelSelect: $('#modelSelect'),
  presetSelect: $('#presetSelect'),
  useMemory: $('#useMemory'),
  strictModel: $('#strictModel'),
  chatTitle: $('#chatTitle'),
  memoryCount: $('#memoryCount'),
  ollamaDot: $('#ollamaDot'),
  ollamaStatus: $('#ollamaStatus'),
  composerHint: $('#composerHint'),
  autoSpeak: $('#autoSpeak'),
};

/* ─────────────────────── утилиты ─────────────────────── */

/** Заголовок с кодом доступа (если сервер его требует и код уже введён). */
function authHeaders(extra = {}) {
  const code = localStorage.getItem(LS.accessCode);
  const name = localStorage.getItem(LS.userName);
  const session = localStorage.getItem(LS.session);
  const h = { ...extra };
  if (session) h['X-Session-Token'] = session;
  if (code) h['X-Access-Code'] = code;
  if (name) h['X-User-Name'] = encodeURIComponent(name); // имя гостя (заголовки — только латиница)
  return h;
}

async function api(path, opts = {}, retried = false) {
  const init = { method: opts.method || 'GET', headers: authHeaders({ 'Content-Type': 'application/json' }) };
  if (opts.body !== undefined) init.body = JSON.stringify(opts.body);
  const res = await fetch(API + path, init);
  if (res.status === 401 && !retried) {
    // код сменили на сервере или его ещё нет — спрашиваем и повторяем запрос
    await requireAccess(true);
    return api(path, opts, true);
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const j = await res.json();
      if (j.detail) msg = typeof j.detail === 'string' ? j.detail : j.detail.map(d => d.msg).join('; ');
    } catch { /* пусто */ }
    throw new Error(msg);
  }
  return res.status === 204 ? null : res.json();
}

function toast(text, type = '') {
  const t = document.createElement('div');
  t.className = `toast ${type}`;
  t.textContent = text;
  $('#toasts').appendChild(t);
  setTimeout(() => { t.style.opacity = '0'; t.style.transition = 'opacity .3s'; }, 3200);
  setTimeout(() => t.remove(), 3600);
}

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

/* ─────────────────────── диалоги DARK (вместо prompt/confirm/alert) ─────────────────────── */

/**
 * Универсальный диалог в стиле DARK чат.
 * @param {object} o
 * @param {string} o.title       заголовок
 * @param {string} [o.text]      поясняющий текст
 * @param {string} [o.icon]      символ в заголовке
 * @param {boolean} [o.input]    показать поле ввода (режим prompt)
 * @param {string} [o.value]     начальное значение поля
 * @param {string} [o.placeholder]
 * @param {number} [o.maxLength]
 * @param {string} [o.okText]
 * @param {string|null} [o.cancelText]  null — без кнопки отмены (режим alert)
 * @param {boolean} [o.danger]   красная кнопка опасного действия
 * @returns {Promise<string|boolean|null>} prompt: строка или null; confirm: true/false
 */
function darkDialog(o) {
  return new Promise(resolve => {
    const prevFocus = document.activeElement;
    const overlay = document.createElement('div');
    overlay.className = 'dlg-overlay';
    overlay.innerHTML = `
      <div class="dlg-card ${o.danger ? 'dlg-danger' : ''}" role="alertdialog" aria-modal="true" aria-labelledby="dlgTitle">
        <div class="dlg-head">
          <span class="dlg-icon">${escapeHtml(o.icon || (o.danger ? '☠' : o.input ? '✎' : '✠'))}</span>
          <h3 id="dlgTitle">${escapeHtml(o.title)}</h3>
        </div>
        ${o.text ? `<p class="dlg-text">${escapeHtml(o.text)}</p>` : ''}
        ${o.input ? `<input type="text" class="dlg-input" maxlength="${o.maxLength || 200}" placeholder="${escapeHtml(o.placeholder || '')}" />` : ''}
        <div class="dlg-actions">
          ${o.cancelText === null ? '' : `<button type="button" class="btn btn-ghost" data-r="cancel">${escapeHtml(o.cancelText || 'Отмена')}</button>`}
          <button type="button" class="btn ${o.danger ? 'btn-danger' : 'btn-primary'}" data-r="ok">${escapeHtml(o.okText || 'OK')}</button>
        </div>
        <div class="dlg-hint">Enter — ${escapeHtml((o.okText || 'OK').toLowerCase())} · Esc — ${o.cancelText === null ? 'закрыть' : 'отмена'}</div>
      </div>`;

    const input = $('.dlg-input', overlay);
    const okBtn = $('[data-r="ok"]', overlay);
    if (input) input.value = o.value || '';

    const close = result => {
      document.removeEventListener('keydown', onKey, true);
      document.removeEventListener('focusin', onFocusIn, true);
      overlay.classList.add('closing');
      setTimeout(() => overlay.remove(), 120);
      if (prevFocus && prevFocus.focus) prevFocus.focus();
      resolve(result);
    };
    const ok = () => {
      if (input) {
        const v = input.value.trim();
        if (!v) { input.classList.add('shake'); setTimeout(() => input.classList.remove('shake'), 400); input.focus(); return; }
        close(v);
      } else {
        close(true);
      }
    };
    const cancel = () => close(input ? null : false);

    // перехват клавиатуры в фазе захвата: диалог перекрывает остальные модалки
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); e.stopImmediatePropagation(); cancel(); }
      else if (e.key === 'Enter' && !e.isComposing) {
        // Enter на кнопке «Отмена» = отмена
        e.preventDefault(); e.stopImmediatePropagation();
        if (document.activeElement?.dataset?.r === 'cancel') cancel(); else ok();
      } else if (e.key === 'Tab') {
        const f = $$('input, button', overlay);
        const i = f.indexOf(document.activeElement);
        e.preventDefault();
        f[(i + (e.shiftKey ? -1 : 1) + f.length) % f.length].focus();
      }
    }

    const focusMain = () => {
      if (input) { input.focus(); input.select(); } else okBtn.focus();
    };
    // фокус не может уйти из открытого диалога (иначе ввод попадёт в поле чата)
    function onFocusIn(e) {
      if (!overlay.contains(e.target)) focusMain();
    }

    overlay.addEventListener('mousedown', e => { if (e.target === overlay) { e.preventDefault(); cancel(); } });
    okBtn.addEventListener('click', ok);
    $('[data-r="cancel"]', overlay)?.addEventListener('click', cancel);
    document.addEventListener('keydown', onKey, true);
    document.addEventListener('focusin', onFocusIn, true);
    document.body.appendChild(overlay);
    focusMain(); // сразу, без requestAnimationFrame: в фоновой вкладке rAF не срабатывает
  });
}

const darkConfirm = (title, text, opts = {}) =>
  darkDialog({ title, text, okText: 'Подтвердить', ...opts });

const darkPrompt = (title, text, value = '', opts = {}) =>
  darkDialog({ title, text, value, input: true, okText: 'Сохранить', ...opts });

const darkAlert = (title, text, opts = {}) =>
  darkDialog({ title, text, okText: 'Понятно', cancelText: null, ...opts });

// страховка: если где-то (в т.ч. в будущем коде) вызовут системные диалоги — показываем DARK-версию
window.alert = msg => { darkAlert('Внимание', String(msg ?? '')); };

/* ─────────────────────── вход по коду доступа ─────────────────────── */

let accessPromise = null;
state.me = null;

/** Статус входа с этим кодом (и именем гостя): {ok, require_name, role, user_name, …}. */
async function fetchAuthStatus(code, name, session = null) {
  const headers = {};
  if (session) headers['X-Session-Token'] = session;
  if (code) headers['X-Access-Code'] = code;
  if (name) headers['X-User-Name'] = encodeURIComponent(name);
  const res = await fetch(API + '/api/auth/status', { headers });
  if (res.status === 429) throw new Error((await res.json()).detail);
  return res.json();
}

/** Компактное тёмное окно входа: код, а для гостевого кода — ещё и имя. Не закрывается без входа. */
function requireAccess(force = false) {
  if (accessPromise) return accessPromise;
  accessPromise = (async () => {
    if (!force) {
      try {
        const st = await fetchAuthStatus(localStorage.getItem(LS.accessCode), localStorage.getItem(LS.userName),
          localStorage.getItem(LS.session));
        if (!st.required || st.ok) { applyProfile(st); return; }
        if (st.session_expired) localStorage.removeItem(LS.session);
      } catch { /* покажем окно */ }
    } else {
      localStorage.removeItem(LS.accessCode);
      localStorage.removeItem(LS.userName);
      localStorage.removeItem(LS.session);
    }
    await new Promise(resolve => {
      const overlay = document.createElement('div');
      overlay.className = 'dlg-overlay access-overlay';
      overlay.innerHTML = `
        <form class="dlg-card access-card" role="dialog" aria-modal="true" aria-labelledby="accessTitle" autocomplete="on">
          <div class="access-mark">D</div>
          <h3 id="accessTitle">DARK чат</h3>
          <p class="dlg-text">Введи код доступа. Командир входит только кодом из Telegram.</p>
          <input type="text" name="username" value="dark" autocomplete="username" hidden />
          <input type="password" class="dlg-input access-code" name="password" autocomplete="current-password"
                 placeholder="Код доступа" maxlength="200" required />
          <div class="access-name-wrap" aria-hidden="true">
            <label class="access-name-label" for="accessName">Как тебя зовут?</label>
            <input type="text" class="dlg-input access-name" id="accessName" maxlength="40" autocomplete="nickname"
                   placeholder="Имя" tabindex="-1" />
          </div>
          <div class="access-error" aria-live="polite"></div>
          <button type="submit" class="btn btn-primary access-btn">Войти</button>
          <button type="button" class="access-alt hidden" data-mode="tg">✈ Командир и «свои» — вход кодом из Telegram</button>
        </form>
        <form class="dlg-card access-card tg-card hidden" role="dialog" aria-modal="true" aria-labelledby="tgTitle" autocomplete="off">
          <div class="access-mark">✈</div>
          <h3 id="tgTitle">Вход с этого устройства</h3>
          <div class="tg-roles" role="radiogroup" aria-label="Кто входит">
            <button type="button" class="tg-role active" data-role="owner" role="radio" aria-checked="true">Командир</button>
            <button type="button" class="tg-role" data-role="trusted" role="radio" aria-checked="false">Свой</button>
          </div>
          <p class="dlg-text tg-step-text">Код придёт в Telegram Командира.</p>
          <input type="text" class="dlg-input tg-who hidden" maxlength="40" placeholder="Твоё имя" autocomplete="nickname" />
          <input type="password" class="dlg-input tg-word hidden" maxlength="100" placeholder="Кодовое слово"
                 autocomplete="off" autocapitalize="off" spellcheck="false" />
          <input type="text" class="dlg-input tg-code hidden" maxlength="6" inputmode="numeric" pattern="[0-9]*"
                 autocomplete="one-time-code" placeholder="Код из Telegram" />
          <div class="access-error tg-error" aria-live="polite"></div>
          <button type="submit" class="btn btn-primary tg-btn">Получить код</button>
          <button type="button" class="access-alt" data-mode="code">← Вход по коду доступа</button>
        </form>`;
      const form = $('form', overlay);
      const input = $('.access-code', overlay);
      const nameWrap = $('.access-name-wrap', overlay);
      const nameInput = $('.access-name', overlay);
      const err = $('.access-error', overlay);
      const btn = $('.access-btn', overlay);
      let needName = false;
      const keepFocus = e => { if (!overlay.contains(e.target)) (needName ? nameInput : input).focus(); };
      overlay.classList.add('access-stack');
      document.addEventListener('focusin', keepFocus, true);
      const showName = () => {
        needName = true;
        nameWrap.classList.add('show');
        nameWrap.setAttribute('aria-hidden', 'false');
        nameInput.tabIndex = 0;
        nameInput.required = true;
        setTimeout(() => nameInput.focus(), 220);
      };
      input.addEventListener('input', () => { // другой код — имя может уже не понадобиться
        if (needName) { needName = false; nameWrap.classList.remove('show'); nameInput.required = false; nameInput.tabIndex = -1; }
      });
      form.addEventListener('submit', async e => {
        e.preventDefault();
        const code = input.value.trim();
        const name = needName ? nameInput.value.trim() : '';
        if (!code || (needName && !name)) return;
        btn.disabled = true; err.textContent = '';
        try {
          const st = await fetchAuthStatus(code, name);
          if (!st.required || st.ok) {
            localStorage.setItem(LS.accessCode, code);
            if (name) localStorage.setItem(LS.userName, name); else localStorage.removeItem(LS.userName);
            document.removeEventListener('focusin', keepFocus, true);
            overlay.remove();
            applyProfile(st);
            resolve();
            return;
          }
          if (st.require_name) {
            showName();
            err.textContent = 'Гостевой код принят. Назови себя.';
            err.classList.add('ok');
          } else {
            err.classList.remove('ok');
            err.textContent = 'Неверный код';
            input.select();
            input.classList.add('shake'); setTimeout(() => input.classList.remove('shake'), 400);
          }
        } catch (ex) {
          err.classList.remove('ok');
          err.textContent = ex.message || 'Сервер недоступен';
        }
        btn.disabled = false;
      });
      // ── вход кодом из Telegram (если сервер его поддерживает)
      const tgForm = $('.tg-card', overlay);
      const tgWho = $('.tg-who', overlay), tgCode = $('.tg-code', overlay), tgBtn = $('.tg-btn', overlay);
      const tgErr = $('.tg-error', overlay), tgText = $('.tg-step-text', overlay);
      const tgWord = $('.tg-word', overlay);
      let tgSent = false, tgRole = 'owner';
      const tgReset = () => {
        tgSent = false; tgCode.classList.add('hidden'); tgCode.required = false; tgCode.value = '';
        tgBtn.textContent = 'Получить код'; tgErr.textContent = ''; tgWho.disabled = false; tgWord.disabled = false;
        const trusted = tgRole === 'trusted';
        tgWho.classList.toggle('hidden', !trusted); tgWho.required = trusted;
        tgWord.classList.toggle('hidden', !trusted); tgWord.required = trusted;
        tgText.textContent = trusted ? 'Имя и кодовое слово. Запрос уйдёт Командиру — код придёт после его одобрения.'
          : 'Код придёт в Telegram Командира.';
        overlay.querySelectorAll('.tg-role').forEach(b => {
          b.classList.toggle('active', b.dataset.role === tgRole);
          b.setAttribute('aria-checked', String(b.dataset.role === tgRole));
        });
      };
      overlay.addEventListener('click', e => {
        const r = e.target.closest('.tg-role');
        if (!r || tgSent) return;
        tgRole = r.dataset.role;
        tgReset();
        (tgRole === 'trusted' ? tgWho : tgBtn).focus();
      });
      overlay.addEventListener('click', e => {
        const alt = e.target.closest('.access-alt');
        if (!alt) return;
        const toTg = alt.dataset.mode === 'tg';
        form.classList.toggle('hidden', toTg);
        tgForm.classList.toggle('hidden', !toTg);
        tgReset();
        (toTg ? (tgRole === 'trusted' ? tgWho : tgBtn) : input).focus();
      });
      fetchAuthStatus(null, null).then(st => {
        if (st.telegram_login) $('.access-alt[data-mode="tg"]', overlay).classList.remove('hidden');
        if (!st.trusted_login) $('.tg-role[data-role="trusted"]', overlay).classList.add('hidden');
      }).catch(() => {});
      tgForm.addEventListener('submit', async e => {
        e.preventDefault();
        const who = tgRole === 'owner' ? 'Командир' : tgWho.value.trim();
        if (!who || (tgRole === 'trusted' && !tgSent && !tgWord.value.trim())) return;
        tgBtn.disabled = true; tgErr.textContent = ''; tgErr.classList.remove('ok');
        try {
          if (!tgSent) {
            const res = await fetch(API + '/api/auth/otp/request', { method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ who, codeword: tgRole === 'trusted' ? tgWord.value : null,
                                     device: navigator.userAgent }) });
            const j = await res.json();
            if (!res.ok) {
              if (tgRole === 'trusted') { tgWord.value = ''; tgWord.focus(); }
              throw new Error(j.detail || `HTTP ${res.status}`);
            }
            tgSent = true; tgWho.disabled = true; tgWord.value = ''; tgWord.disabled = true;
            tgCode.classList.remove('hidden'); tgCode.required = true; tgCode.focus();
            tgBtn.textContent = 'Войти';
            tgErr.textContent = j.message; tgErr.classList.add('ok');
          } else {
            const res = await fetch(API + '/api/auth/otp/verify', { method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ who, code: tgCode.value.trim(), device: navigator.userAgent }) });
            const j = await res.json();
            if (!res.ok) throw new Error(j.detail || `HTTP ${res.status}`);
            localStorage.setItem(LS.session, j.token);
            localStorage.removeItem(LS.accessCode);
            localStorage.removeItem(LS.userName);
            document.removeEventListener('focusin', keepFocus, true);
            overlay.remove();
            applyProfile({ ...j, required: true });
            resolve();
            return;
          }
        } catch (ex) {
          tgErr.textContent = ex.message || 'Сервер недоступен';
          if (tgSent && !/не одобрил/.test(ex.message || '')) {
            tgCode.select(); tgCode.classList.add('shake'); setTimeout(() => tgCode.classList.remove('shake'), 400);
          }
        }
        tgBtn.disabled = false;
      });
      document.body.appendChild(overlay);
      input.focus();
    });
  })().finally(() => { accessPromise = null; });
  return accessPromise;
}

/* ─────────────────────── профиль и роли ─────────────────────── */

const ROLE_UI = { owner: 'Командир', friend: 'Свой', guest: 'Гость' };
const TIER_CLASS = { owner: 'owner', trusted: 'friend', others: 'guest' };
const isOwner = () => !state.me || state.me.role === 'owner';

/** Запоминает, кто вошёл, и прячет то, что доступно только Командиру. */
function applyProfile(st) {
  state.me = st && st.role ? st : { role: 'owner', user_id: 'owner', user_name: 'Командир', required: false };
  state.authRequired = !!(st && st.required);
  const me = state.me;
  document.body.classList.remove('role-owner', 'role-friend', 'role-guest', 'not-owner');
  document.body.classList.add(`role-${me.role}`);
  if (me.role !== 'owner') document.body.classList.add('not-owner');
  const box = $('#profileBox');
  box.classList.remove('hidden');
  $('#profileAvatar').textContent = (me.user_name || '?').trim().charAt(0).toUpperCase() || '?';
  $('#profileName').textContent = me.user_name || 'Без имени';
  const badge = $('#profileRole');
  // уровень доступа считает сервер: «свой» со снятым статусом или «Предатель» показан как гость
  const tier = me.tier || (me.role === 'owner' ? 'owner' : me.role === 'friend' ? 'trusted' : 'others');
  badge.textContent = me.tier_label || ROLE_UI[me.role] || me.role;
  badge.className = `role-badge role-${TIER_CLASS[tier] || 'guest'}`;
  $('#logoutBtn').classList.toggle('hidden', !state.authRequired);
  $('#openAccessBtn').classList.toggle('hidden', !(me.role === 'owner' && state.authRequired));
  $('#openJournalBtn').classList.toggle('hidden', !(me.role === 'owner' && state.authRequired));
  if (me.role === 'owner' && state.authRequired) startJournalBadge();
}

$('#logoutBtn').addEventListener('click', async () => {
  const yes = await darkConfirm('Выйти?', 'Вход этого устройства будет завершён, код и имя забыты. Чаты останутся на сервере.',
    { okText: 'Выйти' });
  if (!yes) return;
  if (localStorage.getItem(LS.session)) {
    try { await fetch(API + '/api/auth/logout', { method: 'POST', headers: authHeaders() }); } catch { /* офлайн */ }
  }
  localStorage.removeItem(LS.accessCode);
  localStorage.removeItem(LS.userName);
  localStorage.removeItem(LS.session);
  localStorage.removeItem(LS.lastSession);
  location.reload();
});

/* ─────────────────────── журнал и отчёты (Командир) ─────────────────────── */

const JOURNAL = { tab: 'incidents', timer: null, summary: null };
const ROLE_SHORT = { friend: 'Свой', guest: 'Гость' };

async function refreshJournalBadge() {
  if (!isOwner() || !state.authRequired) return;
  try {
    const s = await api('/api/admin/activity/summary');
    JOURNAL.summary = s;
    const badge = $('#journalBadge');
    badge.textContent = s.unreviewed_incidents > 99 ? '99+' : String(s.unreviewed_incidents);
    badge.classList.toggle('hidden', !s.unreviewed_incidents);
    badge.title = `Непроверенных инцидентов: ${s.unreviewed_incidents} · новых сообщений: ${s.new_messages}`;
  } catch { /* не критично */ }
}

function startJournalBadge() {
  refreshJournalBadge();
  clearInterval(JOURNAL.timer);
  JOURNAL.timer = setInterval(refreshJournalBadge, 60000);
}

function renderJournalSummary(s) {
  const box = $('#jSummary');
  if (!s) { box.innerHTML = ''; return; }
  const people = s.users.slice(0, 8).map(u => `
    <span class="j-person ${u.incidents ? 'hot' : ''}" title="${escapeHtml(u.topics.join(' · '))}">
      ${escapeHtml(u.user_name || '?')} <i>${u.messages}</i>${u.incidents ? ` <em>⚠ ${u.incidents}</em>` : ''}
    </span>`).join('');
  box.innerHTML = `
    <div class="j-stats">
      <span><b class="${s.unreviewed_incidents ? 'hot' : ''}">${s.unreviewed_incidents}</b> непроверенных инцидентов</span>
      <span><b>${s.new_messages}</b> новых сообщений</span>
      <span><b>${s.new_visitors}</b> новых собеседников</span>
      <span class="muted">за ${s.days} дн.</span>
    </div>
    ${people ? `<div class="j-people">${people}</div>` : ''}`;
  const sel = $('#jUser');
  const cur = sel.value;
  sel.innerHTML = '<option value="">Все собеседники</option>' + s.users.map(u =>
    `<option value="${escapeHtml(u.user_id)}">${escapeHtml(u.user_name || '?')} · ${ROLE_SHORT[u.role] || u.role}</option>`).join('');
  if (s.users.some(u => u.user_id === cur)) sel.value = cur;
}

function journalEntry(e) {
  const chat = e.chat_id && e.chat_exists
    ? `<button class="tool-btn" data-act="open" title="Открыть чат">↗ ${escapeHtml(e.chat_title || 'чат')}</button>`
    : (e.chat_id ? '<span class="muted">чат удалён</span>' : '');
  const reviewBtn = e.reviewed_by_owner ? '<span class="j-ok">✓ проверено</span>'
    : `<button class="tool-btn" data-act="review" title="Отметить проверенным">✓ Проверено</button>`;
  return `
    <div class="j-item ${e.is_incident ? 'incident' : ''} ${e.reviewed_by_owner ? 'reviewed' : ''}" data-id="${e.id}" data-chat="${escapeHtml(e.chat_id || '')}">
      <div class="j-top">
        <span class="role-badge role-${e.role}">${ROLE_SHORT[e.role] || e.role}</span>
        <b class="j-name">${escapeHtml(e.user_name || '?')}</b>
        <span class="j-time">${fmtTime(e.timestamp)}</span>
        ${e.is_incident ? `<span class="j-reason" title="${e.incident_source === 'model' ? 'Отметила модель' : 'Сработал фильтр'}">⚠ ${escapeHtml(e.incident_reason || 'инцидент')}</span>` : ''}
        <span class="j-actions">${chat}${reviewBtn}</span>
      </div>
      <blockquote class="j-quote">${escapeHtml(e.user_message || '—')}</blockquote>
      ${e.assistant_reply ? `<details class="j-reply"><summary>Ответ DARK</summary><div>${escapeHtml(e.assistant_reply)}</div></details>` : ''}
    </div>`;
}

async function loadJournal() {
  const list = $('#journalList');
  const params = new URLSearchParams({ limit: '200' });
  if (JOURNAL.tab === 'incidents') params.set('incidents_only', 'true');
  if ($('#jUnreviewed').checked) params.set('unreviewed_only', 'true');
  if ($('#jUser').value) params.set('user_id', $('#jUser').value);
  try {
    const [items, summary] = await Promise.all([api(`/api/admin/activity?${params}`), api('/api/admin/activity/summary')]);
    JOURNAL.summary = summary;
    renderJournalSummary(summary);
    $('#jIncCount').textContent = summary.unreviewed_incidents || '';
    $('#jActCount').textContent = summary.new_messages || '';
    list.innerHTML = items.length ? items.map(journalEntry).join('') : `<div class="empty">${
      JOURNAL.tab === 'incidents' ? 'Выпадов против Командира не зафиксировано.' : 'Друзья и гости пока не писали.'}</div>`;
  } catch (err) {
    list.innerHTML = `<div class="empty">${escapeHtml(err.message)}</div>`;
  }
  refreshJournalBadge();
}

$('#openJournalBtn').addEventListener('click', () => { openModal('#journalModal'); closeSidebar(); loadJournal(); });
$$('.journal-tab').forEach(b => b.addEventListener('click', () => {
  JOURNAL.tab = b.dataset.tab;
  $$('.journal-tab').forEach(x => x.classList.toggle('active', x === b));
  loadJournal();
}));
$('#jUnreviewed').addEventListener('change', loadJournal);
$('#jUser').addEventListener('change', loadJournal);
$('#jMarkAll').addEventListener('click', async () => {
  const inc = JOURNAL.tab === 'incidents';
  const ids = $$('.j-item:not(.reviewed)', $('#journalList')).map(n => Number(n.dataset.id));
  if (!ids.length) { toast('Нечего отмечать'); return; }
  try {
    const r = await api('/api/admin/activity/mark-reviewed', { method: 'POST', body: { ids, incidents_only: inc } });
    toast(`Отмечено проверенным: ${r.marked}`, 'ok');
    loadJournal();
  } catch (err) { toast(err.message, 'error'); }
});
$('#journalList').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const item = btn.closest('.j-item');
  if (btn.dataset.act === 'open') {
    closeModal($('#journalModal'));
    await openSession(item.dataset.chat);
    return;
  }
  try {
    await api('/api/admin/activity/mark-reviewed', { method: 'POST', body: { ids: [Number(item.dataset.id)] } });
    loadJournal();
  } catch (err) { toast(err.message, 'error'); }
});

/* ─────────────────────── доступ и коды (Командир) ─────────────────────── */

async function loadCodes() {
  const list = $('#codeList');
  try {
    const codes = await api('/api/admin/codes');
    if (!codes.length) {
      list.innerHTML = '<div class="empty">Кодов пока нет. Создай именной код для друга или общий гостевой.</div>';
      return;
    }
    list.innerHTML = codes.map(c => `
      <div class="code-item" data-code="${escapeHtml(c.code)}">
        <span class="role-badge role-${c.role}">${c.role === 'friend' ? 'Свой' : 'Гость'}</span>
        <span class="code-name">${escapeHtml(c.role === 'friend' ? c.user_name : 'общий · имя при входе')}</span>
        <code class="code-value">${escapeHtml(c.code)}</code>
        <span class="code-date">${c.created_at ? fmtTime(c.created_at) : ''}</span>
        <button class="tool-btn" data-act="copy" title="Скопировать код">⧉</button>
        <button class="tool-btn code-del" data-act="delete" title="Отозвать код">✕</button>
      </div>`).join('');
  } catch (err) {
    list.innerHTML = `<div class="empty">${escapeHtml(err.message)}</div>`;
  }
}

$('#openAccessBtn').addEventListener('click', () => {
  openModal('#accessModal'); closeSidebar(); loadCodes(); loadPeople(); loadDevices();
});

/* ─────── «свои»: подтверждение, снятие статуса, Telegram (Командир) ─────── */

async function loadPeople() {
  const list = $('#peopleList'), note = $('#tgNote');
  try {
    const data = await api('/api/admin/people');
    state.people = data.people;
    note.textContent = !data.telegram
      ? 'Вход через Telegram выключен: задай TELEGRAM_BOT_TOKEN в .env (бот — через @BotFather).'
      : data.owner_telegram ? 'Вход через Telegram включён. Командир получает код в свой чат и уведомление о каждом новом устройстве.'
        : 'Бот подключён, но чат Командира не задан: впиши OWNER_TELEGRAM_CHAT_ID в .env (узнать — «Кто писал боту»).';
    note.classList.toggle('warn', !data.telegram || !data.owner_telegram);
    if (!data.people.length) {
      list.innerHTML = '<div class="empty">Подтверждённых «своих» пока нет.</div>';
      return;
    }
    list.innerHTML = data.people.map(p => {
      const st = p.traitor ? ['guest', 'Предатель · по досье'] : p.status === 'trusted' ? ['friend', 'Свой ✓'] : ['guest', 'Статус снят'];
      return `
      <div class="code-item person-item" data-id="${escapeHtml(p.user_id)}">
        <span class="role-badge role-${st[0]}">${st[1]}</span>
        <span class="code-name">${escapeHtml(p.name)}</span>
        <span class="person-meta">${p.telegram_chat_id ? `✈ ${escapeHtml(p.telegram_chat_id)}` : '✈ не привязан'}
          · устройств: ${p.sessions}${p.codes.length ? ` · код: ${p.codes.map(escapeHtml).join(', ')}` : ''}</span>
        <button class="tool-btn" data-act="tg" title="Привязать Telegram">✈</button>
        <button class="tool-btn" data-act="status" title="${p.status === 'trusted' ? 'Снять статус «своего»' : 'Подтвердить снова'}">${p.status === 'trusted' ? '⛔' : '✓'}</button>
        <button class="tool-btn code-del" data-act="delete" title="Удалить из списка">✕</button>
      </div>`;
    }).join('');
  } catch (err) {
    list.innerHTML = `<div class="empty">${escapeHtml(err.message)}</div>`;
  }
}

async function loadDevices() {
  const list = $('#deviceList');
  try {
    const items = await api('/api/admin/sessions');
    list.innerHTML = items.length ? items.map(d => `
      <div class="code-item" data-id="${d.id}">
        <span class="role-badge role-${d.role === 'owner' ? 'owner' : 'friend'}">${d.role === 'owner' ? 'Командир' : 'Свой'}</span>
        <span class="code-name">${escapeHtml(d.user_name)}${d.current ? ' · <b>это устройство</b>' : ''}</span>
        <span class="person-meta">${escapeHtml(d.device)} · был ${fmtTime(d.last_seen)}</span>
        <button class="tool-btn code-del" data-act="revoke" title="Завершить вход этого устройства">✕</button>
      </div>`).join('')
      : '<div class="empty">Входов через Telegram пока нет. Вход по коду доступа сюда не попадает.</div>';
  } catch (err) {
    list.innerHTML = `<div class="empty">${escapeHtml(err.message)}</div>`;
  }
}

$('#personForm').addEventListener('submit', async e => {
  e.preventDefault();
  const name = $('#personName').value.trim();
  if (!name) return;
  try {
    await api('/api/admin/people', { method: 'POST', body: { name } });
    $('#personName').value = '';
    toast(`${name} — подтверждённый «свой». Привяжи Telegram или выдай именной код.`, 'ok');
    loadPeople();
  } catch (err) { toast(err.message, 'error'); }
});

$('#peopleList').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const id = btn.closest('.person-item').dataset.id;
  const p = (state.people || []).find(x => x.user_id === id);
  if (!p) return;
  try {
    if (btn.dataset.act === 'status') {
      const revoke = p.status === 'trusted';
      if (revoke && !await darkConfirm(`Снять статус «своего» с ${p.name}?`,
        'DARK закроет для него архив и разведданные, все его устройства будут разлогинены.', { okText: 'Снять', danger: true })) return;
      await api(`/api/admin/people/${encodeURIComponent(id)}`, { method: 'PATCH', body: { status: revoke ? 'revoked' : 'trusted' } });
      toast(revoke ? `${p.name}: статус снят` : `${p.name} снова «свой»`, 'ok');
    } else if (btn.dataset.act === 'delete') {
      if (!await darkConfirm(`Удалить ${p.name} из списка?`,
        'Профиль, его именные коды и входы устройств будут удалены. Чаты останутся.', { okText: 'Удалить', danger: true })) return;
      await api(`/api/admin/people/${encodeURIComponent(id)}`, { method: 'DELETE' });
      toast(`${p.name} удалён(а) из списка`, 'ok');
      loadCodes();
    } else if (btn.dataset.act === 'tg') {
      let chats = [];
      try { chats = await api('/api/admin/telegram/chats'); } catch (err) { toast(err.message, 'error'); }
      const guess = chats.find(c => c.name.toLowerCase().includes(p.name.toLowerCase())) || chats[0];
      const listText = chats.length ? 'Кто недавно писал боту: ' + chats.map(c =>
        `${c.name}${c.username ? ' @' + c.username : ''} — ${c.chat_id}`).join('; ')
        : 'Пусть человек напишет боту /start, затем открой это окно снова.';
      const chat = await darkPrompt(`Telegram для ${p.name}`, `chat_id, куда слать коды входа. ${listText}`,
        p.telegram_chat_id || guess?.chat_id || '', { placeholder: 'chat_id (число), пусто — отвязать', maxLength: 32 });
      if (chat === null) return;
      await api(`/api/admin/people/${encodeURIComponent(id)}`, { method: 'PATCH', body: { telegram_chat_id: chat.trim() } });
      if (chat.trim()) {
        await api('/api/admin/telegram/test', { method: 'POST', body: { chat_id: chat.trim() } });
        toast(`Telegram привязан: ${p.name} получил(а) проверочное сообщение`, 'ok');
      } else toast('Telegram отвязан', 'ok');
    }
    loadPeople(); loadDevices();
  } catch (err) { toast(err.message, 'error'); }
});

$('#deviceList').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act="revoke"]');
  if (!btn) return;
  const item = btn.closest('.code-item');
  if (!await darkConfirm('Завершить вход устройства?', 'На нём придётся снова войти кодом из Telegram.', { okText: 'Завершить', danger: true })) return;
  try {
    await api(`/api/admin/sessions/${item.dataset.id}`, { method: 'DELETE' });
    toast('Вход завершён', 'ok');
    loadDevices(); loadPeople();
  } catch (err) { toast(err.message, 'error'); }
});
$('#codeForm').addEventListener('submit', async e => {
  e.preventDefault();
  const body = { role: 'guest', user_name: '', code: $('#codeValue').value.trim() || null };
  try {
    const c = await api('/api/admin/codes', { method: 'POST', body });
    $('#codeValue').value = '';
    await loadCodes();
    await copyText(c.code);
    toast(`Код ${c.code} создан и скопирован`, 'ok');
  } catch (err) { toast(err.message, 'error'); }
});
$('#codeList').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const code = btn.closest('.code-item').dataset.code;
  if (btn.dataset.act === 'copy') {
    await copyText(code);
    toast('Код скопирован', 'ok');
    return;
  }
  const yes = await darkConfirm('Отозвать код?',
    `Код «${code}» перестанет работать сразу. Чаты этого человека останутся — их видно Командиру по галочке «все».`,
    { danger: true, okText: 'Отозвать' });
  if (!yes) return;
  try {
    await api(`/api/admin/codes/${encodeURIComponent(code)}`, { method: 'DELETE' });
    toast('Код отозван', 'ok');
    loadCodes();
  } catch (err) { toast(err.message, 'error'); }
});

/* ─────────────── озвучка: единственный «ласковый аниме-голос» (edge-tts через /api/tts) ─────────────── */

const TTS = {
  available: false, // есть ли edge-tts на сервере
  node: null,       // сообщение, которое сейчас читается
  token: 0,         // номер текущего чтения: старые очереди после отмены игнорируются
  audio: null,
  audioStop: null,
};

/** Отделяет первую строку, если это название/заголовок: «# …» или целиком жирная строка «**…**». */
function stripSpeechTitle(md) {
  const lines = md.replace(/^\s*\n/, '').split('\n');
  if (lines.length > 1) {
    const first = lines[0].trim();
    if (/^#{1,6}\s+\S/.test(first) || /^(\*\*|__)[^*_\n]{1,120}\1:?$/.test(first)) return lines.slice(1).join('\n');
  }
  return md;
}

/** Готовит копию ответа к озвучке: без названия, служебных меток, markdown, ссылок, тегов и эмодзи.
 *  Само сообщение в чате не меняется. Та же чистка повторяется на сервере (server/speech.py). */
function cleanForSpeech(md) {
  let t = String(md || '');
  t = t.replace(/_?\[(?:ответ прерван|ответ не получен)[^\]]*\]_?/gi, ' ');                 // служебные пометки
  t = stripSpeechTitle(t);
  t = t.replace(/^\s*(?:DARK(?:\s+(?:Стратег|чат|Strategist))?|Ассистент|Assistant|Ответ|Answer)\s*[:—–-]\s*/i, '');
  t = t.replace(/(`{3,}|~{3,})[\s\S]*?(?:\1|$)/g, '\nФрагмент кода пропущен.\n');
  t = t.replace(/!\[[^\]]*\]\([^)]*\)/g, ' ');
  t = t.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1');
  t = t.replace(/https?:\/\/\S+/g, ' ссылка ');
  t = t.replace(/<\/?[a-zA-Z][^>]*>/g, ' ');           // html-теги
  t = t.replace(/`([^`]*)`/g, '$1');
  t = t.replace(/^\s{0,3}#{1,6}\s*/gm, '');          // заголовки
  t = t.replace(/^\s*>\s?/gm, '');                     // цитаты
  t = t.replace(/^\s*([-*+•]|\d+[.)])\s+/gm, '');      // маркеры списков
  t = t.replace(/^\s*([-*_]\s*){3,}$/gm, '\n');        // горизонтальные линии
  t = t.replace(/\*\*|__|~~|\*|(?<!\w)_|_(?!\w)/g, ''); // жирный/курсив
  t = t.replace(/\|/g, ', ');                          // таблицы
  t = t.replace(/[\p{Extended_Pictographic}\u{1F1E6}-\u{1F1FF}️‍⃣]/gu, ''); // эмодзи
  t = t.replace(/[✠☠⛧⚔✉✎⟳★☆◉○■▍➤⧉↺♪→←↑↓]/g, '');
  t = t.replace(/[<>{}[\]\\^=#@$%&]/g, ' ');
  t = t.replace(/[ \t]+/g, ' ');
  t = t.replace(/\s*\n+\s*/g, '. ');                   // строки → паузы
  t = t.replace(/([.!?…:;,])(\s*\.)+/g, '$1');         // «:.» → «:», «..» → «.»
  t = t.replace(/\s+([.,!?…:;])/g, '$1');             // «думай .» → «думай.»
  return t.replace(/^[.\s]+/, '').trim();
}

/** Режет текст на куски по предложениям: следующий кусок синтезируется, пока играет текущий. */
function splitForSpeech(text, max = 400) {
  const sentences = text.match(/[^.!?…]+[.!?…]*\s*/g) || [text];
  const chunks = [];
  let cur = '';
  for (let s of sentences) {
    while (s.length > max) {
      let cut = s.lastIndexOf(', ', max);
      if (cut < max / 2) cut = s.lastIndexOf(' ', max);
      if (cut <= 0) cut = max;
      if (cur.trim()) { chunks.push(cur.trim()); cur = ''; }
      chunks.push(s.slice(0, cut + 1).trim());
      s = s.slice(cut + 1);
    }
    if (cur && (cur + s).length > max) { chunks.push(cur.trim()); cur = ''; }
    cur += s;
  }
  if (cur.trim()) chunks.push(cur.trim());
  return chunks.filter(c => /[\p{L}\p{N}]/u.test(c));
}

function setSpeakingUI(node) {
  $$('.msg.msg-speaking').forEach(n => {
    n.classList.remove('msg-speaking');
    const b = $('.speak', n);
    if (b) { b.innerHTML = '▶ Озвучить'; b.classList.remove('active'); b.title = 'Озвучить'; }
  });
  TTS.node = node;
  if (node && node.isConnected) {
    node.classList.add('msg-speaking');
    const b = $('.speak', node);
    if (b) {
      b.innerHTML = '<span class="eq"><i></i><i></i><i></i></span> Стоп';
      b.classList.add('active');
      b.title = 'Остановить озвучку';
    }
  }
}

/** Останавливает текущую озвучку. */
function stopSpeech() {
  TTS.token++;
  if (TTS.audio) { TTS.audio.pause(); TTS.audio = null; }
  if (TTS.audioStop) { TTS.audioStop(); TTS.audioStop = null; }
  setSpeakingUI(null);
}

/** Диктор один — пресет сервера. Сохранённый раньше выбор голоса из браузера стираем. */
async function initTtsVoices() {
  localStorage.removeItem('dark.ttsVoice');
  const sel = $('#ttsVoice');
  let data = { available: false, voices: [] };
  try { data = await api('/api/tts/voices'); } catch { /* сервер без озвучки */ }
  TTS.available = !!data.available;
  if (!sel) return;
  const v = (data.voices || [])[0];
  sel.innerHTML = v ? `<option value="${escapeHtml(v.id)}">${escapeHtml(v.label)}</option>`
    : '<option value="">Озвучка недоступна</option>';
  sel.disabled = true; // выбирать не из чего — это подпись текущего диктора
}

async function speakNode(node, { auto = false } = {}) {
  stopSpeech();
  if (!TTS.available) {
    if (!auto) toast('Озвучка недоступна: на сервере не установлен edge-tts', 'error');
    return;
  }
  const token = ++TTS.token;
  const text = cleanForSpeech(node._raw);
  if (!text) { if (!auto) toast('В этом сообщении нечего озвучивать'); return; }
  const chunks = splitForSpeech(text);
  setSpeakingUI(node);
  const synth = chunk => fetch(API + '/api/tts', {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ text: chunk }),
  }).then(async r => {
    if (!r.ok) {
      let msg = `HTTP ${r.status}`;
      try { msg = (await r.json()).detail || msg; } catch { /* пусто */ }
      throw new Error(msg);
    }
    return URL.createObjectURL(await r.blob());
  });
  let next = synth(chunks[0]);
  next.catch(() => {});
  for (let i = 0; i < chunks.length; i++) {
    let url;
    try {
      url = await next;
    } catch (e) {
      if (token === TTS.token) { stopSpeech(); toast(`Озвучка: ${e.message}`, 'error'); }
      return;
    }
    if (i + 1 < chunks.length) { next = synth(chunks[i + 1]); next.catch(() => {}); } // готовим следующий кусок заранее
    if (token !== TTS.token) { URL.revokeObjectURL(url); return; }
    const audio = new Audio(url);
    TTS.audio = audio;
    try {
      await new Promise((resolve, reject) => {
        TTS.audioStop = resolve;
        audio.onended = resolve;
        audio.onerror = () => reject(new Error('браузер не смог проиграть звук'));
        audio.play().catch(reject);
      });
    } catch (e) {
      if (token === TTS.token) {
        stopSpeech();
        if (e.name === 'NotAllowedError') toast('Браузер заблокировал автоозвучку — нажми «Озвучить» у сообщения.', 'error');
        else toast(`Озвучка прервалась: ${e.message}`, 'error');
      }
      return;
    } finally {
      URL.revokeObjectURL(url);
    }
    if (token !== TTS.token) return;
  }
  if (token === TTS.token) { TTS.audio = null; setSpeakingUI(null); }
}

function toggleSpeak(node) {
  if (TTS.node === node) stopSpeech();
  else speakNode(node);
}

window.addEventListener('pagehide', () => { if (TTS.audio) TTS.audio.pause(); });

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
  }
}

function parseDate(iso) {
  return iso ? new Date(iso) : new Date();
}

function dayGroup(iso) {
  const d = parseDate(iso);
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const diff = (today - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 86400000;
  if (diff <= 0) return 'Сегодня';
  if (diff === 1) return 'Вчера';
  if (diff < 7) return 'Последние 7 дней';
  if (diff < 30) return 'Последние 30 дней';
  return d.toLocaleDateString('ru-RU', { month: 'long', year: 'numeric' });
}

function fmtTime(iso) {
  return parseDate(iso).toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
}

/* ─────────────────────── markdown ─────────────────────── */

if (window.marked) {
  marked.setOptions({ gfm: true, breaks: true });
}

function fallbackMarkdown(text) {
  const parts = String(text).split(/(```[\s\S]*?(?:```|$))/g);
  return parts.map(p => {
    const m = p.match(/^```([\w+-]*)\n?([\s\S]*?)(?:```)?$/);
    if (m && p.startsWith('```')) {
      return `<pre><code class="language-${escapeHtml(m[1] || 'plaintext')}">${escapeHtml(m[2])}</code></pre>`;
    }
    let h = escapeHtml(p);
    h = h.replace(/^### (.*)$/gm, '<h3>$1</h3>')
      .replace(/^## (.*)$/gm, '<h2>$1</h2>')
      .replace(/^# (.*)$/gm, '<h1>$1</h1>')
      .replace(/^&gt; (.*)$/gm, '<blockquote>$1</blockquote>')
      .replace(/^[-*] (.*)$/gm, '• $1')
      .replace(/`([^`\n]+)`/g, '<code>$1</code>')
      .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>')
      .replace(/\n/g, '<br>');
    return h;
  }).join('');
}

function renderMarkdown(text) {
  // без DOMPurify не доверяем HTML из marked — используем безопасный упрощённый рендер
  if (window.marked && window.DOMPurify) {
    return DOMPurify.sanitize(marked.parse(String(text)));
  }
  return fallbackMarkdown(text);
}

function enhanceCode(container) {
  $$('pre', container).forEach(pre => {
    if (pre.parentElement.classList.contains('code-block')) return;
    const code = pre.querySelector('code') || pre;
    const langClass = Array.from(code.classList).find(c => c.startsWith('language-'));
    const lang = langClass ? langClass.replace('language-', '') : 'text';

    const wrap = document.createElement('div');
    wrap.className = 'code-block';
    const head = document.createElement('div');
    head.className = 'code-head';
    head.innerHTML = `<span>${escapeHtml(lang)}</span>`;
    const btn = document.createElement('button');
    btn.className = 'code-copy';
    btn.type = 'button';
    btn.textContent = 'Копировать';
    btn.addEventListener('click', async () => {
      await copyText(code.innerText);
      btn.textContent = 'Скопировано ✓';
      btn.classList.add('copied');
      setTimeout(() => { btn.textContent = 'Копировать'; btn.classList.remove('copied'); }, 1600);
    });
    head.appendChild(btn);
    pre.replaceWith(wrap);
    wrap.appendChild(head);
    wrap.appendChild(pre);

    if (window.hljs && code !== pre) {
      try {
        if (lang !== 'text' && lang !== 'plaintext' && !hljs.getLanguage(lang)) {
          code.className = '';
        }
        hljs.highlightElement(code);
      } catch { /* язык не поддерживается — оставляем как есть */ }
    }
  });
}

/* ─────────────────────── статус Ollama и модели ─────────────────────── */

function setOllamaStatus(online, text) {
  state.ollamaOnline = online;
  el.ollamaDot.className = `dot ${online ? 'ok' : 'bad'}`;
  el.ollamaStatus.textContent = text;
}

async function loadModels() {
  try {
    const data = await api('/api/models');
    state.modelInfo = data.models; // [{name, provider}]
    state.models = data.models.map(m => m.name);
    state.defaultModel = data.default;
    state.offlineModels = data.models.filter(m => m.offline).map(m => m.name);
    state.cloudMode = !!data.cloud_mode;
    const local = data.models.filter(m => m.provider === 'ollama' && !m.offline).length;
    const cloudModels = data.models.filter(m => m.provider && m.provider !== 'ollama');
    const cloud = cloudModels.length;
    const providers = [...new Set(cloudModels.map(m => m.provider_label || m.provider))].join(', ');
    const cloudPart = cloud ? ` · облако: ${cloud} (${providers})` : '';
    if (data.cloud_mode) {
      setOllamaStatus(cloud > 0, cloud ? `Облачный режим · моделей: ${cloud} (${providers})` : 'Облачный режим: не задан ни один ключ API');
    } else if (data.online) {
      setOllamaStatus(true, `Ollama онлайн · моделей: ${local}${cloudPart}`);
    } else if (cloud) {
      setOllamaStatus(false, `Ollama офлайн · облако: ${cloud} (${providers})`);
    } else {
      setOllamaStatus(false, 'Ollama недоступна — запусти «ollama serve»');
    }
    renderModelSelect();
  } catch (e) {
    setOllamaStatus(false, 'Сервер DARK недоступен');
  }
}

const modelMeta = n => (state.modelInfo || []).find(m => m.name === n);
/** Облачная модель (Gemini, DeepSeek, OpenRouter, OpenAI) — по данным сервера, иначе по имени. */
const isCloudModel = n => {
  const info = modelMeta(n);
  return info ? info.provider !== 'ollama' : /^(gemini|deepseek-(flash|v\d)|anthropic\/|openai\/|google\/)/i.test(n || '');
};
const modelSeesImages = n => !!modelMeta(n)?.vision;

function renderModelSelect(selected) {
  const current = selected || el.modelSelect.value || localStorage.getItem(LS.model) || state.defaultModel;
  const names = [...state.models];
  if (state.defaultModel && !names.includes(state.defaultModel)) names.unshift(state.defaultModel);
  if (current && !names.includes(current)) names.unshift(current);
  const offline = n => (state.offlineModels || []).includes(n) || (state.cloudMode && !isCloudModel(n));
  const option = (n, withProvider = false) => {
    const info = modelMeta(n);
    const prov = withProvider && info && info.provider !== 'ollama' && info.provider !== 'gemini' ? ` · ${info.provider_label}` : '';
    const mark = offline(n) ? ' (офлайн)'
      : !state.models.includes(n) ? (isCloudModel(n) ? ' (нет ключа)' : ' (не установлена)')
      : info?.unavailable ? ` (сейчас: ${info.unavailable})` : '';
    const eye = info?.vision ? ' 👁' : '';
    return `<option value="${escapeHtml(n)}"${offline(n) ? ' disabled' : ''}>${escapeHtml(n)}${prov}${eye}${mark}</option>`;
  };
  // в облаке локальных моделей нет вовсе — прячем, чтобы не путать
  const local = names.filter(n => !isCloudModel(n) && !state.cloudMode);
  const cloud = names.filter(isCloudModel);
  const deep = cloud.filter(n => modelTier(n) === 'deep');
  const fastBy = {};
  cloud.filter(n => modelTier(n) !== 'deep').forEach(n => {
    const label = modelMeta(n)?.provider_label || 'Облако';
    (fastBy[label] = fastBy[label] || []).push(n);
  });
  el.modelSelect.innerHTML =
    (local.length ? `<optgroup label="Локальные · Ollama (офлайн)">${local.map(n => option(n)).join('')}</optgroup>` : '') +
    (deep.length ? `<optgroup label="Стратегия и глубокий анализ">${deep.map(n => option(n, true)).join('')}</optgroup>` : '') +
    Object.entries(fastBy).map(([label, list]) =>
      `<optgroup label="${escapeHtml(label)} · быстрые">${list.map(n => option(n)).join('')}</optgroup>`).join('');
  const usable = names.filter(n => !offline(n));
  el.modelSelect.value = current && usable.includes(current) ? current
    : (state.defaultModel && usable.includes(state.defaultModel) ? state.defaultModel : (usable[0] || names[0] || ''));
  el.modelSelect.title = modelTitle(el.modelSelect.value);
}

/** deep — сильная модель для стратегии и глубокого анализа (думает дольше), fast — быстрая. */
const modelTier = n => modelMeta(n)?.tier || 'fast';
const modelTitle = n => {
  if (!isCloudModel(n)) return 'Локальная модель Ollama — работает офлайн';
  const info = modelMeta(n);
  const who = info?.provider_label || 'Облако';
  const base = modelTier(n) === 'deep'
    ? `${who}: стратегия и глубокий анализ — думает дольше, держит детали длинных логов`
    : `${who}: быстрая модель для обычного чата и лёгких задач`;
  return base + (info?.vision ? ' · видит картинки' : '') + (info?.unavailable ? ` · сейчас пропускается: ${info.unavailable}` : '');
};

/* ─────────────────────── пресеты ─────────────────────── */

async function loadPresets() {
  state.presets = await api('/api/presets');
  renderPresetSelect();
}

function defaultPresetId() {
  const def = state.presets.find(p => p.is_default) || state.presets[0];
  return def ? def.id : null;
}

function renderPresetSelect(selected) {
  const stored = Number(localStorage.getItem(LS.preset)) || null;
  let current = selected ?? (Number(el.presetSelect.value) || stored || defaultPresetId());
  if (!state.presets.some(p => p.id === current)) current = defaultPresetId();
  el.presetSelect.innerHTML = state.presets.map(p =>
    `<option value="${p.id}">${escapeHtml(p.name)}${p.is_default ? ' ★' : ''}</option>`
  ).join('');
  if (current) el.presetSelect.value = String(current);
}

/* ─────────────────────── сессии ─────────────────────── */

async function loadSessions() {
  const all = isOwner() && $('#showAllChats')?.checked;
  state.sessions = await api(`/api/sessions${all ? '?all=true' : ''}`);
  renderSessions();
}

function renderSessions() {
  const q = el.sessionSearch.value.trim().toLowerCase();
  const list = state.sessions.filter(s => !q || s.title.toLowerCase().includes(q));
  if (!list.length) {
    el.sessionList.innerHTML = `<div class="session-empty">${q ? 'Ничего не найдено' : 'Пока нет чатов.<br>Начни новый.'}</div>`;
    return;
  }
  let html = '';
  let lastGroup = '';
  for (const s of list) {
    const g = dayGroup(s.updated_at);
    if (g !== lastGroup) { html += `<div class="session-group">${escapeHtml(g)}</div>`; lastGroup = g; }
    const picked = state.selectMode && state.selected.has(s.id);
    html += `
      <div class="session-item ${s.id === state.currentId ? 'active' : ''}${picked ? ' picked' : ''}" data-id="${s.id}" title="${escapeHtml(s.title)}">
        ${state.selectMode ? `<input type="checkbox" class="session-check" ${picked ? 'checked' : ''} aria-label="Выбрать чат «${escapeHtml(s.title)}»" />` : ''}
        <span class="session-title">${escapeHtml(s.title)}</span>
        ${s.owner_user_id && state.me && s.owner_user_id !== state.me.user_id
          ? `<span class="session-owner" title="Чат: ${escapeHtml(s.owner_user_name || '')}">${escapeHtml(s.owner_user_name || '?')}</span>` : ''}
        <span class="session-actions">
          <button class="ren" data-act="rename" title="Переименовать">✎</button>
          <button class="del" data-act="delete" title="Удалить">✕</button>
        </span>
      </div>`;
  }
  el.sessionList.innerHTML = html;
  if (state.selectMode) updateSelectBar();
}

el.sessionList.addEventListener('click', async e => {
  const item = e.target.closest('.session-item');
  if (!item) return;
  const id = item.dataset.id;
  if (state.selectMode) { // в режиме выбора клик по чату ставит/снимает галочку
    if (state.selected.has(id)) state.selected.delete(id); else state.selected.add(id);
    renderSessions();
    return;
  }
  const act = e.target.closest('button')?.dataset.act;
  if (act === 'rename') {
    const s = state.sessions.find(x => x.id === id);
    const title = await darkPrompt('Переименовать чат', 'Новое название отобразится в списке чатов слева.',
      s?.title || '', { placeholder: 'Название чата', maxLength: 200 });
    if (title && title.trim()) {
      try {
        await api(`/api/sessions/${id}`, { method: 'PATCH', body: { title: title.trim() } });
        if (id === state.currentId) setTitle(title.trim());
        await loadSessions();
      } catch (err) { toast(err.message, 'error'); }
    }
    return;
  }
  if (act === 'delete') {
    const s = state.sessions.find(x => x.id === id);
    const yes = await darkConfirm('Удалить чат?',
      `«${s?.title || 'Без названия'}» будет удалён вместе со всей историей сообщений. Это действие нельзя отменить.`,
      { danger: true, okText: 'Удалить' });
    if (!yes) return;
    try {
      await api(`/api/sessions/${id}`, { method: 'DELETE' });
      if (id === state.currentId) newChat();
      await loadSessions();
      toast('Чат удалён', 'ok');
    } catch (err) { toast(err.message, 'error'); }
    return;
  }
  if (state.controller) { toast('Дождись окончания ответа или нажми «Стоп»'); return; }
  await openSession(id);
  closeSidebar();
});

el.sessionSearch.addEventListener('input', renderSessions);

function setTitle(t) {
  state.currentTitle = t || 'Новый чат';
  el.chatTitle.textContent = state.currentTitle;
  document.title = `${state.currentTitle} — DARK чат`;
}

async function openSession(id) {
  stopSpeech();
  try {
    const data = await api(`/api/sessions/${id}`);
    state.currentId = data.id;
    localStorage.setItem(LS.lastSession, data.id);
    setTitle(data.title);
    if (data.model) renderModelSelect(data.model);
    if (data.preset_id) renderPresetSelect(data.preset_id);
    el.messages.innerHTML = '';
    if (!data.messages.length) renderWelcome();
    data.messages.forEach(m => appendMessage(m));
    scrollToBottom(true);
    renderSessions();
  } catch (e) {
    toast(`Не удалось открыть чат: ${e.message}`, 'error');
    localStorage.removeItem(LS.lastSession);
    newChat();
  }
}

function newChat() {
  stopSpeech();
  state.currentId = null;
  localStorage.removeItem(LS.lastSession);
  setTitle('Новый чат');
  renderModelSelect(localStorage.getItem(LS.model) || state.defaultModel);
  renderPresetSelect(Number(localStorage.getItem(LS.preset)) || defaultPresetId());
  renderWelcome();
  renderSessions();
  el.input.focus();
}

async function syncSessionSettings() {
  localStorage.setItem(LS.model, el.modelSelect.value);
  localStorage.setItem(LS.preset, el.presetSelect.value);
  if (!state.currentId) return;
  try {
    await api(`/api/sessions/${state.currentId}`, {
      method: 'PATCH',
      body: { model: el.modelSelect.value, preset_id: Number(el.presetSelect.value) },
    });
  } catch (e) { toast(e.message, 'error'); }
}

/* ─────────────────────── отрисовка сообщений ─────────────────────── */

function renderWelcome() {
  el.messages.innerHTML = `
    <div class="welcome">
      <div class="welcome-mark">D</div>
      <h1>DARK <span>чат</span></h1>
      <p>Холодный стратег с долгой памятью. Без нотаций — только расклад сил, варианты ходов и лучший из них.</p>
      <div class="welcome-cards">
        <div class="welcome-card" data-action="analysis">
          <b style="--i:0">✉ Разобрать переписку</b>
          <small>Вставь диалог — получишь мотивы сторон, 2–4 стратегии и готовый ответ.</small>
        </div>
        <div class="welcome-card" data-prompt="Мне предстоят сложные переговоры. Помоги выстроить стратегию: я опишу стороны, мои цели и ограничения, а ты разложи рычаги, риски и сценарии.">
          <b>⚔ Стратегия переговоров</b>
          <small>Расклад сил, рычаги давления, сценарии на 2–3 хода вперёд.</small>
        </div>
        <div class="welcome-card" data-prompt="Разбери мою ситуацию без утешений: где я обманываю себя, какие тут скрытые риски и что делать. Ситуация: ">
          <b>☠ Жёсткий разбор ситуации</b>
          <small>Честный взгляд на слабые места и самообман.</small>
        </div>
        <div class="welcome-card" data-action="memory">
          <b>⛧ Долгая память</b>
          <small>Цели, принципы и правила, которые DARK учитывает во всех чатах.</small>
        </div>
      </div>
    </div>`;
}

el.messages.addEventListener('click', e => {
  const card = e.target.closest('.welcome-card');
  if (!card) return;
  if (card.dataset.action === 'analysis') return openAnalysis();
  if (card.dataset.action === 'memory') return openMemory();
  if (card.dataset.prompt) {
    el.input.value = card.dataset.prompt;
    autosize();
    el.input.focus();
    el.input.setSelectionRange(el.input.value.length, el.input.value.length);
  }
});

function clearWelcome() {
  const w = $('.welcome', el.messages);
  if (w) w.remove();
}

function appendMessage(msg, opts = {}) {
  clearWelcome();
  const isUser = msg.role === 'user';
  const node = document.createElement('div');
  node.className = `msg ${isUser ? 'msg-user' : 'msg-assistant'}`;
  if (msg.id) node.dataset.id = msg.id;
  node._raw = msg.content || '';

  const badge = msg.kind === 'analysis' ? '<span class="badge">разбор</span>' : '';
  const time = msg.created_at ? `<span>${fmtTime(msg.created_at)}</span>` : '';
  const modelTag = !isUser && msg.model ? `<span>· ${escapeHtml(msg.model)}</span>` : '';

  node.innerHTML = `
    <div class="msg-avatar">${isUser ? 'Я' : 'D'}</div>
    <div class="msg-body">
      <div class="msg-meta"><span class="msg-role">${isUser ? 'Ты' : 'DARK'}</span>${badge}${time}${modelTag}<span class="msg-stats"></span></div>
      <div class="msg-content-wrap"><div class="msg-content"></div></div>
      <div class="msg-actions">
        ${isUser ? '' : '<button class="speak" title="Озвучить">▶ Озвучить</button>'}
        <button class="copy" title="Скопировать текст">⧉ Копировать</button>
        <button class="remember owner-only" title="Сохранить в долгую память">⛧ Запомнить</button>
        <button class="save-link owner-only hidden" title="Сохранить ссылку из сообщения в «Долгую память»">🔗 Ссылку в память</button>
        <button class="delete" title="Удалить сообщение">✕</button>
      </div>
    </div>`;

  const content = $('.msg-content', node);
  if (opts.pending) {
    content.innerHTML = '<div class="typing"><span></span><span></span><span></span></div>';
  } else {
    setMessageContent(node, msg.content, isUser && msg.kind !== 'analysis');
  }
  if (!msg.id) $('.delete', node).classList.add('hidden');
  if (opts.pending) $('.speak', node)?.classList.add('hidden'); // озвучить можно только готовый ответ
  if (isUser && msg.attachments?.length) {
    renderMessageFiles(node, msg.attachments);
    if (!(msg.content || '').trim()) $('.msg-content-wrap', node).classList.add('hidden');
  }
  el.messages.appendChild(node);
  return node;
}

function setMessageContent(node, text, plain = false) {
  node._raw = text;
  refreshLinkButton(node);
  const content = $('.msg-content', node);
  if (plain) {
    content.className = 'msg-content plain';
    content.textContent = text;
  } else {
    content.className = 'msg-content markdown';
    content.innerHTML = renderMarkdown(text);
    enhanceCode(content);
  }
}

el.messages.addEventListener('click', async e => {
  const btn = e.target.closest('.msg-actions button');
  if (!btn) return;
  const node = btn.closest('.msg');
  const text = node._raw || '';
  if (btn.classList.contains('speak')) {
    toggleSpeak(node);
  } else if (btn.classList.contains('copy')) {
    await copyText(text);
    toast('Скопировано', 'ok');
  } else if (btn.classList.contains('save-link')) {
    await quickSaveLink(text);
  } else if (btn.classList.contains('remember')) {
    openMemory({ content: text.slice(0, MEMORY.maxChars), category: 'note', sourceId: Number(node.dataset.id) || null });
  } else if (btn.classList.contains('delete')) {
    const id = node.dataset.id;
    if (!id) return;
    const yes = await darkConfirm('Удалить сообщение?',
      'Сообщение исчезнет из истории чата, и модель больше не будет его учитывать.',
      { danger: true, okText: 'Удалить' });
    if (!yes) return;
    try {
      await api(`/api/messages/${id}`, { method: 'DELETE' });
      if (TTS.node === node) stopSpeech();
      node.remove();
      if (!$('.msg', el.messages)) renderWelcome();
    } catch (err) { toast(err.message, 'error'); }
  }
});

function isNearBottom() {
  const m = el.messages;
  return m.scrollHeight - m.scrollTop - m.clientHeight < 140;
}

function scrollToBottom(force = false) {
  if (force || isNearBottom()) el.messages.scrollTop = el.messages.scrollHeight;
}

/* ─────────────────────── стриминг ─────────────────────── */

function setStreamingUI(on) {
  el.sendBtn.classList.toggle('hidden', on);
  el.stopBtn.classList.toggle('hidden', !on);
  $('#anSubmit').disabled = on;
  el.composerHint.textContent = on ? 'DARK думает…' : '';
}

// сколько терпеть полную тишину от сервера (он шлёт ping раз в 10 с)
const STREAM_SILENCE_MS = 60_000;

/**
 * Отправляет запрос на потоковый эндпоинт и рисует ответ по мере генерации.
 * @param {string} url
 * @param {object} body
 * @param {{userText:string, kind:string, restoreToInput?:boolean}} opts
 */
async function runStream(url, body, opts) {
  if (state.controller) return;
  const controller = new AbortController();
  state.controller = controller;
  setStreamingUI(true);
  stopSpeech(); // новый вопрос — старая озвучка больше не нужна

  const userNode = appendMessage({ role: 'user', content: opts.userText, kind: opts.kind,
                                   attachments: opts.attachments });
  const botNode = appendMessage({ role: 'assistant', content: '' }, { pending: true });
  scrollToBottom(true);

  let text = '';
  let renderQueued = false;
  let finished = false;
  let watchdog = null;
  let stalled = false;
  const content = $('.msg-content', botNode);

  // строка под ответом: по умолчанию только «модель · время» (+ «↪ запасная», если был фолбэк);
  // память, сводка, токены и причины переключений — во всплывающей подсказке
  const info = { requested: body.model, model: null, switches: [], memory: 0, summary: null,
                 sec: null, tokens: null, tps: null };
  const renderInfo = (final = false) => {
    const st = $('.msg-stats', botNode);
    const parts = [];
    const model = info.model || (final ? info.requested : null);
    if (model) parts.push(info.switches.length ? `↪ ${model}` : model);
    if (final && info.sec) parts.push(`${info.sec.toFixed(1)} с`);
    st.textContent = parts.join(' · ');
    st.classList.toggle('fallback', info.switches.length > 0);
    const tip = [];
    if (info.switches.length) tip.push(`Запасная модель (выбрана ${info.requested}):`, ...info.switches);
    if (info.memory) tip.push(`Записей памяти в контексте: ${info.memory}`);
    if (info.summary) tip.push(`Начало чата сжато в сводку, в окне целиком: ${info.summary}`);
    if (info.tokens) tip.push(`Токенов ответа: ${info.tokens}${info.tps ? ` (${info.tps.toFixed(1)} ток/с)` : ''}`);
    st.title = tip.join('\n');
  };

  const render = () => {
    renderQueued = false;
    const stick = isNearBottom();
    content.className = 'msg-content markdown streaming-cursor';
    content.innerHTML = renderMarkdown(text);
    if (stick) scrollToBottom(true);
  };

  const finalize = (note) => {
    if (finished) return;
    finished = true;
    if (text) {
      setMessageContent(botNode, note ? `${text}\n\n${note}` : text);
      $('.speak', botNode)?.classList.remove('hidden');
    } else {
      botNode.remove();
    }
  };

  const handleEvent = ev => {
    switch (ev.type) {
      case 'meta': {
        const isNew = state.currentId !== ev.session_id;
        state.currentId = ev.session_id;
        localStorage.setItem(LS.lastSession, ev.session_id);
        userNode.dataset.id = ev.user_message_id;
        $('.delete', userNode).classList.remove('hidden');
        setTitle(ev.title);
        info.requested = ev.model;
        if (isNew) loadSessions();
        break;
      }
      case 'status':
        // сервер сжимает начало длинного чата в сводку — показываем, что он не завис
        if (!text) content.innerHTML = `<span class="msg-status">${escapeHtml(ev.message)}</span>`;
        el.composerHint.textContent = ev.message;
        break;
      case 'notice':
        toast(ev.message, 'error');
        break;
      case 'model_switch': {
        info.switches.push(`${ev.from} → ${ev.to}: ${ev.reason}${ev.code ? ` [${ev.code}]` : ''}`);
        info.model = ev.to;
        renderInfo();
        break;
      }
      case 'context': {
        el.composerHint.textContent = 'DARK думает…';
        info.memory = ev.memory_used || 0;
        info.summary = ev.summary_used ? ev.in_window : null;
        renderInfo();
        break;
      }
      case 'token':
        text += ev.content;
        if (!renderQueued) { renderQueued = true; requestAnimationFrame(render); }
        break;
      case 'error': {
        if (ev.user_message_removed) {
          userNode.remove();
          if (opts.restoreToInput && !el.input.value.trim()) { el.input.value = opts.userText; autosize(); }
          if (opts.attachments?.length && !state.attachments.length) { // файлы не потерялись
            state.attachments = opts.attachments;
            renderAttachList();
          }
        }
        if (text) {
          finalize();
          const err = document.createElement('div');
          err.className = 'msg-error';
          err.textContent = `⚠ ${ev.message}`;
          $('.msg-body', botNode).appendChild(err);
        } else {
          finished = true;
          content.className = 'msg-content';
          content.innerHTML = `<div class="msg-error">⚠ ${escapeHtml(ev.message)}</div>`;
          $$('.msg-actions button', botNode).forEach(b => b.classList.add('hidden'));
          if (ev.user_message_removed) {
            // сервер убрал вопрос — его можно отправить заново одной кнопкой (таймаут, перегрузка, сеть)
            const retry = document.createElement('button');
            retry.type = 'button';
            retry.className = 'btn btn-outline btn-sm msg-retry';
            retry.textContent = '↻ Повторить';
            retry.addEventListener('click', () => {
              if (state.controller) { toast('Дождись окончания текущего ответа'); return; }
              botNode.remove();
              if (el.input.value.trim() === opts.userText.trim()) { el.input.value = ''; autosize(); }
              if (opts.attachments?.length && state.attachments === opts.attachments) {
                state.attachments = []; renderAttachList();
              }
              runStream(url, body, opts);
            });
            $('.msg-error', content).appendChild(retry);
          }
        }
        toast(ev.message, 'error');
        break;
      }
      case 'done': {
        finalize();
        if (ev.assistant_message_id) {
          botNode.dataset.id = ev.assistant_message_id;
          $('.delete', botNode).classList.remove('hidden');
        }
        const s = ev.stats || {};
        if (s.model) info.model = s.model;
        if (s.total_duration) info.sec = s.total_duration / 1e9;
        info.tokens = s.eval_count || null;
        if (s.eval_count && s.eval_duration) info.tps = s.eval_count / (s.eval_duration / 1e9);
        renderInfo(true);
        if (el.autoSpeak.checked && text && botNode.isConnected) speakNode(botNode, { auto: true });
        break;
      }
    }
  };

  try {
    const res = await fetch(API + url, {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json', Accept: 'text/event-stream' }),
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    if (res.status === 401) {
      handleEvent({ type: 'error', message: 'Нужен код доступа — введи его и отправь сообщение ещё раз.', user_message_removed: true });
      requireAccess(true);
      return;
    }
    if (!res.ok || !res.body) {
      let msg = `HTTP ${res.status}`;
      try { const j = await res.json(); if (j.detail) msg = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail); } catch { /* пусто */ }
      handleEvent({ type: 'error', message: msg, user_message_removed: true });
      return;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    // сервер шлёт ping каждые 10 с; минута полной тишины — соединение мертво, не висим вечно
    let lastByte = Date.now();
    watchdog = setInterval(() => {
      if (Date.now() - lastByte > STREAM_SILENCE_MS) { stalled = true; controller.abort(); }
    }, 5000);
    while (true) {
      const { value, done } = await reader.read();
      lastByte = Date.now();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const chunk = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        for (const line of chunk.split('\n')) {
          if (!line.startsWith('data:')) continue;
          try { handleEvent(JSON.parse(line.slice(5).trim())); } catch { /* битый фрагмент */ }
        }
      }
    }
    if (!finished) {
      // стрим закрылся без done/error — сервер упал посреди ответа
      if (text) finalize();
      else handleEvent({ type: 'error', message: 'Сервер оборвал ответ без объяснений. Загляни в data/server.log', user_message_removed: false });
    }
  } catch (e) {
    if (e.name === 'AbortError' && stalled) {
      handleEvent({ type: 'error', message: 'Сервер не отвечает больше минуты — запрос прерван. Проверь, что DARK чат и Ollama запущены.', user_message_removed: false });
    } else if (e.name === 'AbortError') {
      finalize('_[ответ прерван]_');
      if (!text) toast('Генерация остановлена');
    } else {
      handleEvent({ type: 'error', message: `Сеть: ${e.message}`, user_message_removed: false });
    }
  } finally {
    clearInterval(watchdog);
    state.controller = null;
    setStreamingUI(false);
    loadSessions().catch(() => {});
    el.input.focus();
  }
}

async function sendMessage() {
  const text = el.input.value.trim();
  const files = state.attachments;
  if ((!text && !files.length) || state.controller) return;
  el.input.value = '';
  autosize();
  state.attachments = [];
  renderAttachList();
  await runStream('/api/chat/stream', {
    session_id: state.currentId,
    message: text,
    attachments: files.map(a => isImageAtt(a)
      ? { name: a.name, ext: a.ext, data: a.data }
      : { name: a.name, ext: a.ext, content: a.content }),
    model: el.modelSelect.value || null,
    preset_id: Number(el.presetSelect.value) || null,
    use_memory: el.useMemory.checked,
    strict_model: el.strictModel.checked,
  }, { userText: text, kind: 'chat', restoreToInput: true, attachments: files });
}

el.sendBtn.addEventListener('click', sendMessage);
el.stopBtn.addEventListener('click', () => state.controller?.abort());

el.input.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    sendMessage();
  }
});

function autosize() {
  el.input.style.height = 'auto';
  el.input.style.height = Math.min(el.input.scrollHeight, 260) + 'px';
}
el.input.addEventListener('input', autosize);

/* ─────────────────────── прикреплённые файлы ─────────────────────── */

const ATTACH = {
  maxFiles: 10,
  maxBytes: 8 * 1024 * 1024,   // защита вкладки от гигантских файлов; сервер хранит до 1 млн символов
  maxChars: 1000000,           // столько сервер сохраняет из одного файла
  exts: ['json', 'txt', 'md', 'markdown', 'csv', 'tsv', 'log', 'xml', 'yaml', 'yml', 'ini', 'toml',
         'html', 'htm', 'sql', 'py', 'js', 'ts'],
  images: { png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', gif: 'image/gif' },
  imageMaxBytes: 25 * 1024 * 1024,  // больше не открываем вовсе
  imageSendBytes: 4.5 * 1024 * 1024, // больше — сжимаем в браузере (сервер принимает до 5 МБ)
  imageMaxSide: 2560,               // скриншоты с мелким текстом остаются читаемыми
};
const imageSrc = a => a.url || (a.data ? `data:${a.mime || 'image/png'};base64,${a.data}` : '');
const isImageAtt = a => a.kind === 'image';
state.attachments = [];

function fmtSize(n) {
  if (n < 1024) return `${n} Б`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10240 ? 1 : 0)} КБ`;
  return `${(n / 1024 / 1024).toFixed(1)} МБ`;
}

function fileIcon(ext) {
  return ext === 'json' ? '{ }' : ['csv', 'tsv'].includes(ext) ? '▦' : ext === 'log' ? '≡' : '¶';
}

/** Короткое описание структуры JSON: «объект · 12 ключей», «массив · 40 элементов». */
function jsonSummary(v) {
  if (Array.isArray(v)) return `массив · ${v.length} элем.`;
  if (v && typeof v === 'object') return `объект · ${Object.keys(v).length} ключ.`;
  return typeof v === 'string' ? 'строка' : typeof v;
}

function fileToDataURL(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result);
    r.onerror = () => reject(new Error(`Не удалось прочитать «${file.name}»`));
    r.readAsDataURL(file);
  });
}

function loadImage(url) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error('Файл не открывается как изображение'));
    img.src = url;
  });
}

/** Фото/скриншот: большие сжимаем (до 2560 px по длинной стороне), мелкие отправляем как есть. */
async function readImage(file, ext) {
  if (file.size > ATTACH.imageMaxBytes) {
    throw new Error(`«${file.name}» весит ${fmtSize(file.size)} — максимум ${fmtSize(ATTACH.imageMaxBytes)}.`);
  }
  let url = await fileToDataURL(file);
  let mime = ATTACH.images[ext] || file.type || 'image/png';
  const img = await loadImage(url).catch(() => { throw new Error(`«${file.name}» не открывается как картинка.`); });
  let { naturalWidth: w, naturalHeight: h } = img;
  const tooBig = file.size > ATTACH.imageSendBytes || Math.max(w, h) > ATTACH.imageMaxSide * 1.5;
  let compressed = false;
  if (tooBig && ext !== 'gif') {
    const k = Math.min(1, ATTACH.imageMaxSide / Math.max(w, h));
    w = Math.round(w * k); h = Math.round(h * k);
    const canvas = document.createElement('canvas');
    canvas.width = w; canvas.height = h;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#fff'; // прозрачный PNG не станет чёрным в JPEG
    ctx.fillRect(0, 0, w, h);
    ctx.drawImage(img, 0, 0, w, h);
    for (const q of [0.9, 0.82, 0.72, 0.6]) {
      url = canvas.toDataURL('image/jpeg', q);
      if (url.length * 0.75 <= ATTACH.imageSendBytes) break;
    }
    mime = 'image/jpeg';
    compressed = true;
  }
  const data = url.split(',', 2)[1] || '';
  const bytes = Math.round(data.length * 0.75);
  if (bytes > ATTACH.imageSendBytes * 1.1) throw new Error(`«${file.name}» слишком тяжёлый даже после сжатия.`);
  let name = file.name || `скриншот.${ext}`;
  if (compressed && !/\.jpe?g$/i.test(name)) name = name.replace(/\.[^.]+$/, '') + '.jpg';
  return { name, ext: compressed ? 'jpg' : ext, kind: 'image', mime, size: bytes, data, url,
           summary: `${w}×${h}${compressed ? ' · сжато' : ''}` };
}

/** Текст файла в правильной кодировке: UTF-8, UTF-16 (логи PowerShell, с BOM) или Windows-1251. */
async function decodeTextFile(file) {
  const buf = new Uint8Array(await file.arrayBuffer());
  if (buf[0] === 0xFF && buf[1] === 0xFE) return new TextDecoder('utf-16le').decode(buf.subarray(2));
  if (buf[0] === 0xFE && buf[1] === 0xFF) return new TextDecoder('utf-16be').decode(buf.subarray(2));
  if (buf[0] === 0xEF && buf[1] === 0xBB && buf[2] === 0xBF) return new TextDecoder('utf-8').decode(buf.subarray(3));
  // UTF-16 без BOM: каждый второй байт — ноль
  const sample = buf.subarray(0, 4096);
  let zerosOdd = 0;
  for (let i = 1; i < sample.length; i += 2) if (sample[i] === 0) zerosOdd++;
  if (sample.length > 64 && zerosOdd > sample.length / 4) return new TextDecoder('utf-16le').decode(buf);
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(buf);
  } catch {
    return new TextDecoder('windows-1251').decode(buf); // старые логи и выгрузки Windows
  }
}

/** Читает файл как текст и готовит вложение. Для JSON — проверка и красивое форматирование. */
async function readAttachment(file) {
  let ext = (file.name.includes('.') ? file.name.split('.').pop() : '').toLowerCase();
  if (!ATTACH.images[ext] && /^image\/(png|jpeg|webp|gif)$/.test(file.type)) ext = file.type.split('/')[1].replace('jpeg', 'jpg');
  if (ATTACH.images[ext]) return readImage(file, ext);
  if (!ATTACH.exts.includes(ext)) {
    throw new Error(`«${file.name}»: формат .${ext || '?'} не поддерживается. Можно: картинки PNG, JPG, WEBP, GIF и файлы ${ATTACH.exts.map(e => '.' + e).join(', ')}`);
  }
  if (file.size > ATTACH.maxBytes) {
    throw new Error(`«${file.name}» весит ${fmtSize(file.size)} — максимум ${fmtSize(ATTACH.maxBytes)}.`);
  }
  let text = await decodeTextFile(file);
  if (text.includes('\u0000')) throw new Error(`«${file.name}» похож на бинарный файл, а не на текст.`);
  if (!text.trim()) throw new Error(`«${file.name}» пустой.`);
  const item = { name: file.name, ext, size: file.size, content: text, jsonValid: null, summary: '', truncated: false };
  if (ext === 'json') {
    try {
      const data = JSON.parse(text);
      const pretty = JSON.stringify(data, null, 2);
      item.content = pretty.length <= ATTACH.maxChars ? pretty : JSON.stringify(data); // большой — компактно
      item.jsonValid = true;
      item.summary = jsonSummary(data);
    } catch (e) {
      item.jsonValid = false;
      item.summary = 'невалидный JSON';
      item.jsonError = e.message;
    }
  }
  if (item.content.length > ATTACH.maxChars) {
    item.content = item.content.slice(0, ATTACH.maxChars);
    item.truncated = true;
  }
  return item;
}

async function addFiles(files) {
  let images = 0;
  for (const file of files) {
    if (state.attachments.length >= ATTACH.maxFiles) {
      toast(`Можно прикрепить не больше ${ATTACH.maxFiles} файлов`, 'error');
      break;
    }
    try {
      const item = await readAttachment(file);
      state.attachments.push(item);
      if (isImageAtt(item)) images++;
      if (item.jsonValid === false) {
        darkAlert('JSON с ошибкой',
          `В «${item.name}» ошибка синтаксиса JSON: ${item.jsonError}. ` +
          'Файл можно отправить как обычный текст — DARK увидит его как есть. Если он не нужен, убери его крестиком.',
          { icon: '⚠' });
      } else if (item.truncated) {
        toast(`«${item.name}» длинный: отправится первые ${ATTACH.maxChars.toLocaleString('ru')} символов`);
      }
    } catch (e) {
      toast(e.message, 'error');
    }
  }
  renderAttachList();
  if (images && !modelSeesImages(el.modelSelect.value)) {
    toast(`${el.modelSelect.value || 'Эта модель'} не видит картинки — для фото и скриншотов выбери модель с 👁`, 'error');
  }
}

function attachChip(a, { removable = false, index = 0 } = {}) {
  if (isImageAtt(a)) {
    const meta = [a.size || a.bytes ? fmtSize(a.size || a.bytes) : '', a.summary || (a.mime || '').split('/')[1]?.toUpperCase()]
      .filter(Boolean).join(' · ');
    return `<span class="attach-chip attach-image" data-index="${index}" title="${escapeHtml(a.name)}">
      <img class="attach-thumb" src="${imageSrc(a)}" alt="" />
      <span class="attach-name">${escapeHtml(a.name)}</span>
      <span class="attach-meta">${escapeHtml(meta)}</span>
      ${removable ? `<button type="button" class="attach-remove" data-index="${index}" title="Убрать картинку" aria-label="Убрать картинку ${escapeHtml(a.name)}">✕</button>` : ''}
    </span>`;
  }
  const ok = a.jsonValid ?? a.json_valid;
  const meta = [a.size ? fmtSize(a.size) : (a.chars ? `${a.chars.toLocaleString('ru')} симв.` : ''),
    a.summary || (a.ext === 'json' ? (ok ? 'JSON' : 'невалидный JSON') : a.ext?.toUpperCase())]
    .filter(Boolean).join(' · ');
  const bad = a.ext === 'json' && ok === false;
  return `<span class="attach-chip${bad ? ' attach-bad' : ''}" data-index="${index}"
      title="${escapeHtml(a.name)}${bad ? ' — отправится как текст' : ''}">
    <span class="attach-ico">${fileIcon(a.ext)}</span>
    <span class="attach-name">${escapeHtml(a.name)}</span>
    <span class="attach-meta">${escapeHtml(meta)}${a.truncated ? ' · урезан' : ''}</span>
    ${removable ? `<button type="button" class="attach-remove" data-index="${index}" title="Убрать файл" aria-label="Убрать файл ${escapeHtml(a.name)}">✕</button>` : ''}
  </span>`;
}

function renderAttachList() {
  const list = $('#attachList');
  list.innerHTML = state.attachments.map((a, i) => attachChip(a, { removable: true, index: i })).join('');
  list.classList.toggle('hidden', !state.attachments.length);
  $('#attachBtn').classList.toggle('active', state.attachments.length > 0);
}

$('#attachBtn').addEventListener('click', () => $('#fileInput').click());
$('#fileInput').addEventListener('change', async e => {
  await addFiles([...e.target.files]);
  e.target.value = ''; // тот же файл можно выбрать ещё раз
});
$('#attachList').addEventListener('click', e => {
  const btn = e.target.closest('.attach-remove');
  if (!btn) return;
  state.attachments.splice(Number(btn.dataset.index), 1);
  renderAttachList();
  el.input.focus();
});
// перетаскивание файлов и картинок в любое место окна чата
const composerEl = $('#composer');
const chatArea = $('main.main');
let dragDepth = 0;
const hasFiles = e => [...(e.dataTransfer?.types || [])].includes('Files');
chatArea.addEventListener('dragenter', e => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth++;
  chatArea.classList.add('drag-over');
});
chatArea.addEventListener('dragover', e => { if (hasFiles(e)) e.preventDefault(); });
chatArea.addEventListener('dragleave', () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) chatArea.classList.remove('drag-over');
});
chatArea.addEventListener('drop', e => {
  dragDepth = 0;
  chatArea.classList.remove('drag-over');
  if (!e.dataTransfer?.files?.length) return;
  e.preventDefault();
  addFiles([...e.dataTransfer.files]);
  el.input.focus();
});
const localStamp = (d = new Date()) => {
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}_${p(d.getHours())}-${p(d.getMinutes())}-${p(d.getSeconds())}`;
};
// Ctrl+V: скриншот или скопированный файл из буфера обмена
el.input.addEventListener('paste', e => {
  const cd = e.clipboardData;
  const files = [...(cd?.files || [])];
  if (!files.length) return;
  const text = cd.getData('text/plain');
  // из Word/браузера вместе с текстом иногда прилетает картинка-копия — тогда вставляем просто текст
  if (text && !files.every(f => f.type.startsWith('image/') && !cd.types.includes('text/html'))) return;
  e.preventDefault();
  addFiles(files.map((f, i) => (f.name && f.name !== 'image.png') ? f
    : new File([f], `скриншот-${localStamp()}${i ? '-' + i : ''}.${(f.type.split('/')[1] || 'png').replace('jpeg', 'jpg')}`, { type: f.type })));
});

/** Файлы в сообщении чата: бейдж + раскрываемый просмотр содержимого. */
function renderMessageFiles(node, files) {
  if (!files?.length) return;
  const box = document.createElement('div');
  box.className = 'msg-files';
  const pics = files.filter(isImageAtt);
  if (pics.length) {
    const grid = document.createElement('div');
    grid.className = `msg-images${pics.length === 1 ? ' single' : ''}`;
    pics.forEach(a => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'msg-image';
      b.title = `${a.name} — открыть в полный размер`;
      b.innerHTML = `<img src="${imageSrc(a)}" alt="${escapeHtml(a.name)}" loading="lazy" />`;
      b.addEventListener('click', () => openLightbox(imageSrc(a), a.name));
      grid.appendChild(b);
    });
    box.appendChild(grid);
  }
  files.filter(a => !isImageAtt(a)).forEach((a, i) => {
    const d = document.createElement('details');
    d.className = 'msg-file';
    d.innerHTML = `<summary>${attachChip(a, { index: i })}</summary><pre class="msg-file-body"></pre>`;
    const body = a.content || '';
    // показываем начало: целиком длинный файл тормозил бы чат
    $('pre', d).textContent = body.length > 6000 ? body.slice(0, 6000) + '\n…' : body;
    box.appendChild(d);
  });
  $('.msg-body', node).insertBefore(box, $('.msg-content-wrap', node));
}

/** Картинка во весь экран: клик или Esc — закрыть. */
function openLightbox(src, name) {
  const box = document.createElement('div');
  box.className = 'lightbox';
  box.setAttribute('role', 'dialog');
  box.setAttribute('aria-label', name || 'Изображение');
  box.innerHTML = `<img src="${src}" alt="${escapeHtml(name || '')}" />
    <div class="lightbox-bar"><span>${escapeHtml(name || '')}</span>
      <a class="tool-btn" href="${src}" download="${escapeHtml(name || 'image')}">⤓ Скачать</a>
      <button type="button" class="tool-btn" data-close>✕</button></div>`;
  const close = () => { box.remove(); document.removeEventListener('keydown', onKey, true); };
  const onKey = e => { if (e.key === 'Escape') { e.stopPropagation(); close(); } };
  box.addEventListener('click', e => { if (!e.target.closest('a')) close(); });
  document.addEventListener('keydown', onKey, true);
  document.body.appendChild(box);
}

/* ─────────────────────── экспорт и импорт чатов (JSON) ─────────────────────── */

state.selectMode = false;
state.selected = new Set();
const exportMemoryBox = $('#exportMemory');
exportMemoryBox.checked = localStorage.getItem('dark.exportMemory') === '1';
exportMemoryBox.addEventListener('change', () =>
  localStorage.setItem('dark.exportMemory', exportMemoryBox.checked ? '1' : '0'));

/** Скачивает ответ сервера как файл (имя — из Content-Disposition). */
async function downloadExport(init) {
  const res = await fetch(API + (init.path || '/api/export') + (init.query || ''), {
    method: init.method || 'GET',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: init.body ? JSON.stringify(init.body) : undefined,
  });
  if (res.status === 401) { await requireAccess(true); return downloadExport(init); }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try { msg = (await res.json()).detail || msg; } catch { /* пусто */ }
    throw new Error(msg);
  }
  const blob = await res.blob();
  const cd = res.headers.get('Content-Disposition') || '';
  const name = (cd.match(/filename="?([^"]+)"?/) || [])[1] || `dark-chat-${new Date().toISOString().slice(0, 10)}.json`;
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
  return name;
}

$('#exportAllBtn').addEventListener('click', async e => {
  if (!state.sessions.length) { toast('Пока нет чатов для экспорта'); return; }
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    const name = await downloadExport({ query: `?include_memory=${exportMemoryBox.checked}` });
    toast(`Сохранено: ${name}`, 'ok');
  } catch (err) { toast(`Экспорт: ${err.message}`, 'error'); }
  btn.disabled = false;
});

function setSelectMode(on) {
  state.selectMode = on;
  if (!on) state.selected.clear();
  $('#selectBar').classList.toggle('hidden', !on);
  $('#selectChatsBtn').classList.toggle('active', on);
  el.sessionList.classList.toggle('selecting', on);
  renderSessions();
}

function updateSelectBar() {
  const n = state.selected.size;
  $('#selectCount').textContent = `Выбрано: ${n}`;
  $('#exportSelectedBtn').disabled = n === 0;
}

$('#selectChatsBtn').addEventListener('click', () => setSelectMode(!state.selectMode));
$('#selectCancelBtn').addEventListener('click', () => setSelectMode(false));
$('#selectAllBtn').addEventListener('click', () => {
  const q = el.sessionSearch.value.trim().toLowerCase();
  state.sessions.filter(s => !q || s.title.toLowerCase().includes(q)).forEach(s => state.selected.add(s.id));
  renderSessions();
});
$('#selectNoneBtn').addEventListener('click', () => { state.selected.clear(); renderSessions(); });
$('#exportSelectedBtn').addEventListener('click', async e => {
  const ids = [...state.selected].filter(id => state.sessions.some(s => s.id === id));
  if (!ids.length) return;
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    const name = await downloadExport({ method: 'POST', body: { chat_ids: ids, include_memory: exportMemoryBox.checked } });
    toast(`Экспортировано чатов: ${ids.length} → ${name}`, 'ok');
    setSelectMode(false);
  } catch (err) { toast(`Экспорт: ${err.message}`, 'error'); btn.disabled = false; }
});

$('#importBtn').addEventListener('click', () => $('#importInput').click());
$('#importInput').addEventListener('change', async e => {
  const file = e.target.files[0];
  e.target.value = '';
  if (!file) return;
  let data;
  try {
    data = JSON.parse(await file.text());
  } catch (err) {
    darkAlert('Файл не читается', `«${file.name}» — не корректный JSON: ${err.message}`, { icon: '⚠' });
    return;
  }
  const chats = Array.isArray(data?.chats) ? data.chats : [];
  const memory = Array.isArray(data?.memory) ? data.memory : [];
  if (!chats.length && !memory.length) {
    darkAlert('Нечего импортировать', 'В файле нет чатов DARK чата. Нужен архив, сохранённый кнопкой «⇩ Все чаты» или «Экспортировать выбранные».', { icon: '⚠' });
    return;
  }
  const msgCount = chats.reduce((n, c) => n + (Array.isArray(c.messages) ? c.messages.length : 0), 0);
  const yes = await darkConfirm('Импорт чатов',
    `Из «${file.name}» будет добавлено чатов: ${chats.length} (сообщений: ${msgCount})` +
    (memory.length ? `, записей памяти: ${memory.length} (повторы пропускаются)` : '') +
    '. Существующие чаты не изменятся — импорт создаёт копии.', { okText: 'Импортировать' });
  if (!yes) return;
  try {
    const r = await api('/api/import', { method: 'POST', body: { format: data.format, version: data.version, chats, memory } });
    await loadSessions();
    refreshMemoryCount().catch(() => {});
    toast(`Импортировано чатов: ${r.imported_chats}, сообщений: ${r.imported_messages}` +
      (memory.length ? `, памяти: ${r.imported_memory}` : ''), 'ok');
  } catch (err) { toast(`Импорт: ${err.message}`, 'error'); }
});

$('#showAllChats').checked = localStorage.getItem('dark.showAllChats') === '1';
$('#showAllChats').addEventListener('change', e => {
  localStorage.setItem('dark.showAllChats', e.target.checked ? '1' : '0');
  loadSessions().catch(err => toast(err.message, 'error'));
});

/* ─────────────────────── модалки (общее) ─────────────────────── */

function openModal(id) { $(id).classList.remove('hidden'); }
function closeModal(modal) { modal.classList.add('hidden'); }

$$('.modal').forEach(modal => {
  modal.addEventListener('mousedown', e => { if (e.target === modal) closeModal(modal); });
  $$('[data-close]', modal).forEach(b => b.addEventListener('click', () => closeModal(modal)));
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    const open = $$('.modal').filter(m => !m.classList.contains('hidden')).pop();
    if (open) closeModal(open);
  }
});

/* ─────────────────────── разбор переписки ─────────────────────── */

function openAnalysis() {
  $('#anNewSession').checked = !state.currentId ? false : $('#anNewSession').checked;
  openModal('#analysisModal');
  setTimeout(() => $('#anConversation').focus(), 50);
}

$('#openAnalysisBtn').addEventListener('click', openAnalysis);
$('#anConversation').addEventListener('input', e => {
  $('#anCounter').textContent = `${e.target.value.length.toLocaleString('ru-RU')} символов`;
});

$('#anSubmit').addEventListener('click', async () => {
  const conversation = $('#anConversation').value.trim();
  if (!conversation) { toast('Вставь переписку', 'error'); $('#anConversation').focus(); return; }
  if (state.controller) { toast('Дождись окончания текущего ответа'); return; }

  const goal = $('#anGoal').value.trim();
  const relation = $('#anRelation').value.trim();
  const ctx = $('#anContext').value.trim();
  const context = [relation && `Кто мы друг другу: ${relation}`, ctx].filter(Boolean).join('\n');
  const newSession = $('#anNewSession').checked;

  // отдельный пресет не нужен: «DARK Стратег» сам включает тактический разбор переписки
  closeModal($('#analysisModal'));
  if (newSession) {
    state.currentId = null;
    el.messages.innerHTML = '';
    setTitle('Новый чат');
  }

  const preview = [
    '### 🩸 Переписка на разбор',
    `**Моя цель:** ${goal || '_не указана_'}`,
    context ? `**Моя позиция / контекст:** ${context}` : '',
    '**Переписка:**\n```text\n' + conversation.replace(/```/g, 'ˋˋˋ') + '\n```',
  ].filter(Boolean).join('\n\n');

  $('#anConversation').value = '';
  $('#anGoal').value = '';
  $('#anRelation').value = '';
  $('#anContext').value = '';
  $('#anCounter').textContent = '0 символов';

  await runStream('/api/analyze/stream', {
    session_id: state.currentId,
    conversation,
    goal,
    context,
    model: el.modelSelect.value || null,
    preset_id: Number(el.presetSelect.value) || null,
    use_memory: el.useMemory.checked,
    strict_model: el.strictModel.checked,
    new_session: newSession,
  }, { userText: preview, kind: 'analysis' });
});

/* ─────────────────────── долгая память ─────────────────────── */

async function loadCategories() {
  state.categories = await api('/api/memory/categories');
  const opts = Object.entries(state.categories)
    .map(([k, v]) => `<option value="${k}">${escapeHtml(v)}</option>`).join('');
  $('#memCategory').innerHTML = opts;
  $('#memFilter').innerHTML = '<option value="">Все категории</option>' + opts;
}

async function loadMemory() {
  state.memoryAll = await api('/api/memory');
  renderMemory();
  updateMemoryCount(state.memoryAll);
}

/* Фильтры и сортировка «Долгой памяти» — та же логика, что у сервера (server/memory.py: filter_items, sort_items). */
const MEM_SCOPE_ORDER = { owner_only: 0, trusted: 1, all: 2 };
const isLinkItem = m => m.category === 'link' || !!m.url;
const memFreshKey = m => `${m.updated_at || m.created_at || ''}|${String(m.id).padStart(10, '0')}`;

function filterMemory(items) {
  const q = $('#memSearch').value.trim().toLowerCase();
  const cat = $('#memFilter').value, scope = $('#memScopeFilter').value;
  const linksOnly = $('#memLinksOnly').getAttribute('aria-pressed') === 'true';
  return items.filter(m => (!cat || m.category === cat) && (!scope || m.scope === scope) && (!linksOnly || isLinkItem(m))
    && (!q || [m.content, m.url, m.link_title, m.link_note].join(' ').toLowerCase().includes(q)));
}

function sortMemory(items, sort) {
  const byFresh = [...items].sort((a, b) => memFreshKey(b).localeCompare(memFreshKey(a)));
  const stable = (arr, key) => arr.map((m, i) => [m, i]).sort((x, y) => key(x[0], y[0]) || x[1] - y[1]).map(x => x[0]);
  const catLabel = m => (state.categories[m.category] || m.category || '').toLowerCase();
  switch (sort) {
    case 'priority': return stable(byFresh, (a, b) => b.priority - a.priority);
    case 'date_desc': return byFresh;
    case 'date_asc': return byFresh.reverse();
    case 'category': return stable(stable(byFresh, (a, b) =>
      (a.link_title || a.content || '').toLowerCase().localeCompare((b.link_title || b.content || '').toLowerCase(), 'ru')),
      (a, b) => catLabel(a).localeCompare(catLabel(b), 'ru'));
    default: return stable(byFresh, (a, b) =>
      ((MEM_SCOPE_ORDER[a.scope] ?? 9) - (MEM_SCOPE_ORDER[b.scope] ?? 9)) || (b.priority - a.priority));
  }
}

/** Адрес для href: только http(s) — то же правило, что на сервере. Иначе null (ссылка не станет кликабельной). */
function safeHttpUrl(raw) {
  const v = String(raw || '').trim();
  if (!/^https?:\/\//i.test(v) || /[\s<>"'`\\]/.test(v)) return null;
  try { const u = new URL(v); return (u.protocol === 'http:' || u.protocol === 'https:') && u.hostname ? v : null; }
  catch { return null; }
}

async function refreshMemoryCount() {
  try { updateMemoryCount(await api('/api/memory')); } catch { /* пусто */ }
}

function updateMemoryCount(items) {
  el.memoryCount.textContent = items.filter(i => i.is_active).length;
}

/** Лимит записи долгой памяти — сервер сообщает свой (MEMORY_MAX_CHARS) в /api/health. */
const MEMORY = { maxChars: 1000000, listPreview: 4000 };
fetch('/api/health').then(r => r.ok ? r.json() : null)
  .then(h => { if (h?.memory_max_chars) { MEMORY.maxChars = h.memory_max_chars; updateMemCounter(); } })
  .catch(() => {});

const fmtNum = n => n.toLocaleString('ru-RU');

/** Счётчик под полем «Содержание»: символы, лимит и примерный объём в токенах. */
function updateMemCounter() {
  const ta = $('#memContent'), out = $('#memCounter');
  if (!ta || !out) return;
  const len = ta.value.trim().length;
  const cyr = (ta.value.match(/[\u0400-\u04FF]/g) || []).length;
  const tokens = Math.round(cyr / 2.3 + (ta.value.length - cyr) / 4);
  const over = len > MEMORY.maxChars;
  out.textContent = `${fmtNum(len)} / ${fmtNum(MEMORY.maxChars)} символов` +
    (len ? ` · ≈${fmtNum(tokens)} ток.` : '') +
    (over ? ` — лишние ${fmtNum(len - MEMORY.maxChars)}` : len > 20000 ? ' — длинная запись: в промпт пойдёт сокращённой, если не влезет' : '');
  out.classList.toggle('over', over);
  out.classList.toggle('long', !over && len > 20000);
  $('#memSave').disabled = over;
}

/** Видимость записи памяти: фильтрует сервер до того, как запись попадёт в контекст DARK. */
const SCOPE_UI = {
  owner_only: ['🔒', 'Секретно', 'Только Командир. Не раскрывается никому — даже «своим»'],
  trusted: ['🤝', 'Свои', 'Командир и подтверждённые «свои»: досье, разведданные, разборы'],
  all: ['👁', 'Чужие', 'Общие сведения. Гостям долгая память не выдаётся вовсе — даже эти записи'],
};
const scopeUi = s => SCOPE_UI[s] || SCOPE_UI.owner_only;
const nextScope = s => ({ owner_only: 'trusted', trusted: 'all', all: 'owner_only' })[s] || 'trusted';

function memoryCard(m) {
  const url = isLinkItem(m) ? safeHttpUrl(m.url) : null;
  const body = url ? `
      <div class="mem-link">
        <a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" class="mem-link-title">${escapeHtml(m.link_title || url)}</a>
        ${m.link_title ? `<div class="mem-link-url">${escapeHtml(url)}</div>` : ''}
        ${m.link_note ? `<div class="mem-link-note">${escapeHtml(m.link_note)}</div>` : ''}
        <button type="button" class="mem-copy-link" data-act="copylink" title="Скопировать адрес">⧉ Копировать ссылку</button>
      </div>`
    : `<div class="mem-content">${m.content.length > MEMORY.listPreview
        ? escapeHtml(m.content.slice(0, MEMORY.listPreview)) + `<span class="mem-more">… ещё ${fmtNum(m.content.length - MEMORY.listPreview)} симв. — ✎ откроет запись целиком</span>`
        : escapeHtml(m.content)}</div>`;
  return `
    <div class="mem-item ${m.is_active ? '' : 'inactive'} ${m.pinned ? 'pinned' : ''} ${m.id === state.memEditingId ? 'editing' : ''}" data-id="${m.id}">
      <div class="mem-top">
        <span class="mem-cat ${m.category}">${escapeHtml(state.categories[m.category] || m.category)}</span>
        <span class="mem-scope ${m.scope}" title="${escapeHtml(scopeUi(m.scope)[2])}">${scopeUi(m.scope)[0]} ${scopeUi(m.scope)[1]}</span>
        <span class="mem-pr" title="Приоритет">★${m.priority}</span>
        <span class="mem-date">${fmtTime(m.updated_at)}</span>
        <span class="mem-actions owner-only">
          <button data-act="scope" title="Видимость: ${escapeHtml(scopeUi(m.scope)[1])} → ${escapeHtml(scopeUi(nextScope(m.scope))[1])}">${scopeUi(nextScope(m.scope))[0]}</button>
          <button data-act="pin" class="${m.pinned ? 'on' : ''}" title="${m.pinned ? 'Открепить' : 'Закрепить (всегда в контексте)'}">★</button>
          <button data-act="toggle" title="${m.is_active ? 'Выключить' : 'Включить'}">${m.is_active ? '◉' : '○'}</button>
          <button data-act="edit" title="Редактировать">✎</button>
          <button data-act="delete" class="del" title="Удалить">✕</button>
        </span>
      </div>
      ${body}
    </div>`;
}

function renderMemory() {
  const list = $('#memoryList');
  const all = state.memoryAll || [];
  const sort = $('#memSort').value || 'access';
  state.memory = sortMemory(filterMemory(all), sort);
  $('#memCount').textContent = all.length ? `${state.memory.length} из ${all.length}` : '';
  if (!all.length) {
    list.innerHTML = '<div class="empty">Память пуста. Добавь цели, принципы, правила и факты о себе —<br>DARK будет учитывать их во всех чатах.</div>';
    return;
  }
  if (!state.memory.length) {
    list.innerHTML = '<div class="empty">Ничего не найдено — измени поиск или фильтры.</div>';
    return;
  }
  // разделители групп: по уровню доступа или по категории — чтобы 70+ записей не сливались
  const groupOf = sort === 'access' ? m => `${scopeUi(m.scope)[0]} ${scopeUi(m.scope)[1]}`
    : sort === 'category' ? m => state.categories[m.category] || m.category : null;
  const counts = {};
  if (groupOf) state.memory.forEach(m => { const g = groupOf(m); counts[g] = (counts[g] || 0) + 1; });
  let last = null;
  list.innerHTML = state.memory.map(m => {
    let head = '';
    if (groupOf && groupOf(m) !== last) {
      last = groupOf(m);
      head = `<div class="mem-group" role="heading" aria-level="4"><span>${escapeHtml(last)}</span><b>${counts[last]}</b></div>`;
    }
    return head + memoryCard(m);
  }).join('');
}

function resetMemoryForm(prefill = {}) {
  state.memEditingId = null;
  state.memSourceMessageId = prefill.sourceId || null;
  $('#memFormTitle').textContent = prefill.content ? 'Запомнить из сообщения' : 'Новая запись';
  $('#memCategory').value = prefill.category || 'fact';
  $('#memContent').value = prefill.content || '';
  $('#memUrl').value = prefill.url || '';
  $('#memLinkTitle').value = prefill.link_title || '';
  $('#memLinkNote').value = prefill.link_note || '';
  toggleLinkFields();
  $('#memPriority').value = 5;
  $('#memPriorityVal').textContent = '5';
  $('#memPinned').checked = false;
  $('#memActive').checked = true;
  $('#memScope').value = 'owner_only';
  $('#memSave').textContent = 'Сохранить';
  updateMemCounter();
  renderMemory();
}

async function openMemory(prefill) {
  openModal('#memoryModal');
  if (!Object.keys(state.categories).length) await loadCategories();
  resetMemoryForm(prefill || {});
  await loadMemory();
  if (prefill?.content) {
    const ta = $('#memContent');
    ta.focus();
    ta.select();
    toast('Сократи текст до сути и сохрани');
  }
}

$('#openMemoryBtn').addEventListener('click', () => { openMemory(); closeSidebar(); });
$('#memContent').addEventListener('input', updateMemCounter);
$('#memPriority').addEventListener('input', e => { $('#memPriorityVal').textContent = e.target.value; });
$('#memCancel').addEventListener('click', () => resetMemoryForm());

// фильтры, поиск и сортировка — мгновенно, без запроса к серверу
$('#memSearch').addEventListener('input', renderMemory);
['#memFilter', '#memScopeFilter', '#memSort'].forEach(sel => $(sel).addEventListener('change', () => {
  if (sel === '#memSort') localStorage.setItem('dark.memSort', $('#memSort').value);
  renderMemory();
}));
$('#memSort').value = localStorage.getItem('dark.memSort') || 'access';
$('#memLinksOnly').addEventListener('click', e => {
  const on = e.currentTarget.getAttribute('aria-pressed') !== 'true';
  e.currentTarget.setAttribute('aria-pressed', String(on));
  renderMemory();
});

/** Категория «Ссылка» — вместо текста поля адреса, заголовка и заметки. */
function toggleLinkFields() {
  const link = $('#memCategory').value === 'link';
  $('#memLinkFields').classList.toggle('hidden', !link);
  $('#memContentField').classList.toggle('hidden', link);
  $('#memUrl').required = link;
  if (link) $('#memSave').disabled = false; else updateMemCounter();
}
$('#memCategory').addEventListener('change', () => { toggleLinkFields(); if ($('#memCategory').value === 'link') $('#memUrl').focus(); });
// вставили в «Содержание» один адрес — сразу превращаем запись в ссылку
$('#memContent').addEventListener('input', () => {
  const v = $('#memContent').value.trim();
  if ($('#memCategory').value !== 'link' && /^https?:\/\/\S+$/i.test(v)) {
    $('#memCategory').value = 'link';
    $('#memUrl').value = v;
    $('#memContent').value = '';
    toggleLinkFields();
    $('#memLinkTitle').focus();
    toast('Похоже на ссылку — заполни заголовок и заметку');
  }
});

$('#memoryForm').addEventListener('submit', async e => {
  e.preventDefault();
  const isLink = $('#memCategory').value === 'link';
  if (isLink && !safeHttpUrl($('#memUrl').value)) {
    toast('Адрес — только http:// или https:// (javascript:, data: и другие схемы запрещены)', 'error');
    $('#memUrl').focus();
    return;
  }
  const content = isLink ? '' : $('#memContent').value.trim();
  if (!isLink && !content) { toast('Пустая запись', 'error'); return; }
  if (content.length > MEMORY.maxChars) {
    toast(`Запись длиннее ${fmtNum(MEMORY.maxChars)} символов — сократи или раздели на несколько`, 'error');
    return;
  }
  const body = {
    category: $('#memCategory').value,
    ...(isLink ? { url: $('#memUrl').value.trim(), link_title: $('#memLinkTitle').value.trim(),
                   link_note: $('#memLinkNote').value.trim() } : { content }),
    priority: Number($('#memPriority').value),
    pinned: $('#memPinned').checked,
    is_active: $('#memActive').checked,
    scope: $('#memScope').value,
  };
  try {
    if (state.memEditingId) {
      await api(`/api/memory/${state.memEditingId}`, { method: 'PUT', body });
      toast('Запись обновлена', 'ok');
    } else {
      await api('/api/memory', { method: 'POST', body: { ...body, source_message_id: state.memSourceMessageId } });
      toast('Сохранено в долгую память', 'ok');
    }
    resetMemoryForm();
    await loadMemory();
    refreshMemoryCount();
  } catch (err) { toast(err.message, 'error'); }
});

$('#memoryList').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const id = Number(btn.closest('.mem-item').dataset.id);
  const item = state.memory.find(m => m.id === id);
  if (!item) return;
  if (btn.dataset.act === 'copylink') {
    await copyText(item.url);
    toast('Ссылка скопирована', 'ok');
    return;
  }
  try {
    switch (btn.dataset.act) {
      case 'pin':
        await api(`/api/memory/${id}`, { method: 'PUT', body: { pinned: !item.pinned } });
        break;
      case 'scope':
        await api(`/api/memory/${id}`, { method: 'PUT', body: { scope: nextScope(item.scope) } });
        toast(`Видимость: ${scopeUi(nextScope(item.scope)).slice(0, 2).join(' ')}`, 'ok');
        break;
      case 'toggle':
        await api(`/api/memory/${id}`, { method: 'PUT', body: { is_active: !item.is_active } });
        break;
      case 'edit':
        state.memEditingId = id;
        state.memSourceMessageId = null;
        $('#memFormTitle').textContent = 'Редактирование';
        $('#memCategory').value = item.category;
        $('#memContent').value = isLinkItem(item) ? '' : item.content;
        $('#memUrl').value = item.url || '';
        $('#memLinkTitle').value = item.link_title || '';
        $('#memLinkNote').value = item.link_note || '';
        if (isLinkItem(item)) $('#memCategory').value = 'link';
        toggleLinkFields();
        updateMemCounter();
        $('#memPriority').value = item.priority;
        $('#memPriorityVal').textContent = item.priority;
        $('#memPinned').checked = item.pinned;
        $('#memActive').checked = item.is_active;
        $('#memScope').value = SCOPE_UI[item.scope] ? item.scope : 'owner_only';
        $('#memSave').textContent = 'Обновить';
        renderMemory();
        (isLinkItem(item) ? $('#memUrl') : $('#memContent')).focus();
        return;
      case 'delete':
        if (!await darkConfirm('Удалить из долгой памяти?',
          `«${item.content.length > 120 ? item.content.slice(0, 120) + '…' : item.content}» — DARK перестанет учитывать эту запись во всех чатах.`,
          { danger: true, okText: 'Удалить', icon: '⛧' })) return;
        await api(`/api/memory/${id}`, { method: 'DELETE' });
        if (state.memEditingId === id) resetMemoryForm();
        toast('Удалено', 'ok');
        break;
    }
    await loadMemory();
    refreshMemoryCount();
  } catch (err) { toast(err.message, 'error'); }
});

/* ─────────────────────── импорт JSON в «Долгую память» (Командир) ─────────────────────── */

const normMem = t => String(t || '').split(/\s+/).filter(Boolean).join(' ').toLowerCase();
const titleMem = t => normMem(String(t || '').trim().split('\n', 1)[0]);

const SCOPE_OPTIONS = `
            <option value="owner_only">🔒 Секретно — только Командир</option>
            <option value="trusted">🤝 Свои — Командир и подтверждённые</option>
            <option value="all">👁 Чужие — для всех (без досье)</option>`;

/** Окно подтверждения: что распознано, распределение по разделам, сколько новых/дублей/отклонено,
 *  отдел (видимость) — как в файле или принудительно, единый приоритет. */
function memImportDialog(files, records, errors = [], preview = null) {
  return new Promise(resolve => {
    const fresh = records.filter(r => !r.dup);
    const sections = Object.entries(preview?.sections || {});
    const overlay = document.createElement('div');
    overlay.className = 'dlg-overlay';
    const prOpts = ['<option value="auto">Авто — по типу данных</option>']
      .concat(Array.from({ length: 10 }, (_, i) => `<option value="${i + 1}">${i + 1}</option>`)).join('');
    overlay.innerHTML = `
      <form class="dlg-card mem-import-card" role="dialog" aria-modal="true" aria-labelledby="miTitle">
        <div class="dlg-head"><div class="dlg-icon">⤒</div><h3 id="miTitle">Импорт в «Долгую память»</h3></div>
        <ul class="mi-files">${files.map(f => `<li><b>${escapeHtml(f.name)}</b> — ${escapeHtml(f.label)} · ${f.count} зап.</li>`).join('')}
          ${errors.map(e => `<li class="mi-error"><b>${escapeHtml(e.name)}</b> — невалидный JSON, пропущен: ${escapeHtml(e.message)}</li>`).join('')}</ul>
        <div class="mi-stats">
          <span>Всего: <b>${records.length}</b></span>
          <span>Новых: <b class="ok">${fresh.length}</b></span>
          <span>Дубликатов: <b class="${records.length - fresh.length ? 'warn' : ''}">${records.length - fresh.length}</b></span>
          ${preview?.invalid ? `<span>Отклонено: <b class="warn">${preview.invalid}</b></span>` : ''}
        </div>
        ${sections.length ? `<table class="mi-sections"><thead><tr><th>Раздел</th><th>Записей</th><th>Новых</th></tr></thead><tbody>
          ${sections.map(([name, c]) => `<tr><td>${escapeHtml(name)}</td><td>${c.total}</td><td>${c.new}</td></tr>`).join('')}
          </tbody></table>` : ''}
        <div class="grid-2 mi-opts">
          <label class="field"><span>Приоритет</span><select id="miPriority">${prOpts}</select></label>
          <label class="field"><span>Отдел (видимость)</span><select id="miScope">
            <option value="auto">Как в файле / по типу данных</option>${SCOPE_OPTIONS}
          </select></label>
        </div>
        <label class="check"><input type="checkbox" id="miSkipDup" checked /><span>Пропустить дубликаты (по тексту, заголовку или адресу ссылки)</span></label>
        <p class="mi-hint">Выгрузка DARK — отделы и категории как в файле. Авто: досье предателей — приоритет 8, остальные досье — 7, видимость «Свои»; «Ветвящиеся заметки» — 5 (6 с толкованием), «Секретно». Прочий JSON — категория, приоритет и видимость из формы «Новая запись».</p>
        ${fresh.length ? `<details class="mi-preview"><summary>Пример записей</summary>${fresh.slice(0, 3).map(r =>
          `<pre>${escapeHtml(r.content.length > 400 ? r.content.slice(0, 400) + '…' : r.content)}</pre>`).join('')}</details>` : ''}
        <div class="dlg-actions">
          <button type="button" class="btn btn-ghost" data-act="cancel">Отмена</button>
          <button type="submit" class="btn btn-primary" id="miOk">Сохранить</button>
        </div>
      </form>`;
    const form = $('form', overlay);
    const okBtn = $('#miOk', overlay);
    const skip = $('#miSkipDup', overlay);
    const updateOk = () => {
      const n = skip.checked ? fresh.length : records.length;
      okBtn.textContent = `Сохранить ${n}`;
      okBtn.disabled = !n;
    };
    skip.addEventListener('change', updateOk);
    updateOk();
    const done = v => { overlay.remove(); document.removeEventListener('keydown', onKey, true); resolve(v); };
    const onKey = e => { if (e.key === 'Escape') { e.stopPropagation(); done(null); } };
    document.addEventListener('keydown', onKey, true);
    $('[data-act="cancel"]', overlay).addEventListener('click', () => done(null));
    overlay.addEventListener('mousedown', e => { if (e.target === overlay) done(null); });
    form.addEventListener('submit', e => {
      e.preventDefault();
      done({ priority: $('#miPriority', overlay).value, scope: $('#miScope', overlay).value, skipDup: skip.checked });
    });
    document.body.appendChild(overlay);
    okBtn.focus();
  });
}

async function importMemoryFiles(fileList) {
  const files = [];
  const errors = [];
  let records = [];
  for (const file of fileList) {
    let data;
    try {
      data = JSON.parse(await file.text());
    } catch (e) {
      errors.push({ name: file.name, message: e.message });
      continue;
    }
    const res = MemImport.parse(data, file.name.replace(/\.json$/i, ''));
    files.push({ name: file.name, label: res.label, count: res.records.length });
    records = records.concat(res.records);
  }
  if (!records.length) {
    if (errors.length) {
      darkAlert('Невалидный JSON', errors.map(e => `«${e.name}» не читается как JSON: ${e.message}`).join('\n'), { icon: '⚠' });
    } else if (files.length) toast('В файлах не нашлось записей для памяти', 'error');
    return;
  }
  const form = { category: $('#memCategory').value === 'link' ? 'note' : ($('#memCategory').value || 'note'),
                 priority: Number($('#memPriority').value) || 5, scope: $('#memScope').value || 'owner_only' };
  const toItem = (r, choice) => ({
    category: r.category || (r.auto ? 'note' : form.category),
    content: r.content || null,
    priority: choice.priority !== 'auto' ? Number(choice.priority) : (r.priority ?? form.priority),
    scope: r.scope || (r.auto ? 'owner_only' : form.scope),
    pinned: !!r.pinned,
    url: r.url || null, link_title: r.link_title || null, link_note: r.link_note || null,
    section: r.section || null,
  });
  const send = async (items, extra) => {
    const sum = { added: 0, skipped: 0, invalid: 0, sections: {} };
    for (let i = 0; i < items.length; i += 500) {
      const res = await api('/api/memory/import', { method: 'POST', body: { items: items.slice(i, i + 500), ...extra } });
      sum.added += res.added; sum.skipped += res.skipped; sum.invalid += res.invalid || 0;
      for (const [k, v] of Object.entries(res.sections || {})) {
        const t = sum.sections[k] || (sum.sections[k] = { total: 0, new: 0 });
        t.total += v.total; t.new += v.new;
      }
    }
    return sum;
  };
  // предпросмотр на сервере: дубли (текст, заголовок, адрес ссылки) и распределение по разделам — до записи
  let preview;
  try {
    preview = await send(records.map(r => toItem(r, { priority: 'auto' })), { dry_run: true, skip_duplicates: true });
  } catch (e) { toast(e.message, 'error'); return; }
  let left = preview.added;  // первые «новые» по порядку — остальные помечаем дублями для подсчёта в окне
  records.forEach(r => { r.dup = left-- <= 0; });
  const choice = await memImportDialog(files, records, errors, preview);
  if (!choice) return;
  const items = records.map(r => toItem(r, choice));
  let added = 0, skipped = 0;
  try {
    const res = await send(items, { skip_duplicates: choice.skipDup,
                                    target_scope: choice.scope !== 'auto' ? choice.scope : null });
    added = res.added; skipped = res.skipped;
    toast(`В память добавлено: ${added}${skipped ? ` · пропущено дубликатов: ${skipped}` : ''}`
      + `${res.invalid ? ` · отклонено: ${res.invalid}` : ''}`, 'ok');
  } catch (e) {
    toast(`Импорт не удался${added ? ` (успели добавить ${added})` : ''}: ${e.message}`, 'error');
  }
  await loadMemory();
  refreshMemoryCount();
}

$('#memImportBtn').addEventListener('click', () => $('#memImportInput').click());

/** Экспорт «Долгой памяти»: весь архив или отдел, одним разделом / по уровням доступа / по категориям. */
function memExportDialog() {
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'dlg-overlay';
    overlay.innerHTML = `
      <form class="dlg-card mem-import-card" role="dialog" aria-modal="true" aria-labelledby="meTitle">
        <div class="dlg-head"><div class="dlg-icon">⤓</div><h3 id="meTitle">Экспорт «Долгой памяти»</h3></div>
        <div class="grid-2 mi-opts">
          <label class="field"><span>Отдел</span><select id="meScope">
            <option value="">Все уровни</option>${SCOPE_OPTIONS}</select></label>
          <label class="field"><span>Разделы в файле</span><select id="meSplit">
            <option value="scope">По уровням доступа</option>
            <option value="category">По категориям</option>
            <option value="none">Одним списком</option></select></label>
        </div>
        <label class="check"><input type="checkbox" id="meLinks" /><span>Только ссылки</span></label>
        <p class="mi-hint">В файле сохраняются отдел, категория, приоритет и поля ссылок каждой записи и метаданные
          разделов — его можно загрузить обратно через «Импорт» без дублей.</p>
        <div class="dlg-actions">
          <button type="button" class="btn btn-ghost" data-act="cancel">Отмена</button>
          <button type="submit" class="btn btn-primary">⤓ Скачать JSON</button>
        </div>
      </form>`;
    $('#meScope', overlay).value = $('#memScopeFilter').value;
    $('#meLinks', overlay).checked = $('#memLinksOnly').getAttribute('aria-pressed') === 'true';
    const done = v => { overlay.remove(); document.removeEventListener('keydown', onKey, true); resolve(v); };
    const onKey = e => { if (e.key === 'Escape') { e.stopPropagation(); done(null); } };
    document.addEventListener('keydown', onKey, true);
    $('[data-act="cancel"]', overlay).addEventListener('click', () => done(null));
    overlay.addEventListener('mousedown', e => { if (e.target === overlay) done(null); });
    $('form', overlay).addEventListener('submit', e => {
      e.preventDefault();
      done({ scope: $('#meScope', overlay).value, split: $('#meSplit', overlay).value, links: $('#meLinks', overlay).checked });
    });
    document.body.appendChild(overlay);
    $('#meScope', overlay).focus();
  });
}

$('#memExportBtn').addEventListener('click', async () => {
  const c = await memExportDialog();
  if (!c) return;
  const q = new URLSearchParams({ split: c.split, sort: $('#memSort').value || 'access' });
  if (c.scope) q.set('scope', c.scope);
  if (c.links) q.set('links_only', 'true');
  try {
    const name = await downloadExport({ path: '/api/memory/export', query: '?' + q });
    toast(`Сохранено: ${name}`, 'ok');
  } catch (e) { toast(e.message, 'error'); }
});
$('#memImportInput').addEventListener('change', async e => {
  const list = [...e.target.files];
  e.target.value = '';
  if (list.length) await importMemoryFiles(list);
});

/* ─────────────────────── редактор пресетов ─────────────────────── */

function renderPresetList() {
  $('#presetList').innerHTML = state.presets.map(p => `
    <div class="preset-item ${p.id === state.presetEditingId ? 'active' : ''}" data-id="${p.id}">
      <div class="p-name">${escapeHtml(p.name)}</div>
      <div class="p-meta">t=${p.temperature} · top_p=${p.top_p}${p.is_builtin ? ' · встроенный' : ''}${p.is_default ? ' · <span class="def">по умолчанию</span>' : ''}</div>
    </div>`).join('') || '<div class="empty">Нет пресетов</div>';
}

function fillPresetForm(p) {
  state.presetEditingId = p ? p.id : null;
  $('#prName').value = p?.name || '';
  $('#prPrompt').value = p?.system_prompt || '';
  $('#prTemp').value = p?.temperature ?? 0.7;
  $('#prTempVal').textContent = Number($('#prTemp').value).toFixed(2);
  $('#prTopP').value = p?.top_p ?? 0.9;
  $('#prTopPVal').textContent = Number($('#prTopP').value).toFixed(2);
  $('#prDefault').checked = !!p?.is_default;
  $('#presetDelete').classList.toggle('hidden', !p);
  $('#presetReset').classList.toggle('hidden', !(p && p.is_builtin));
  renderPresetList();
}

async function openPresets(id) {
  await loadPresets();
  const target = state.presets.find(p => p.id === (id ?? Number(el.presetSelect.value))) || state.presets[0];
  fillPresetForm(target);
  openModal('#presetModal');
}

$('#openPresetsBtn').addEventListener('click', () => { openPresets(); closeSidebar(); });
$('#editPresetBtn').addEventListener('click', () => openPresets(Number(el.presetSelect.value)));
$('#presetNew').addEventListener('click', () => {
  fillPresetForm(null);
  $('#prName').value = 'Мой пресет';
  $('#prName').focus();
  $('#prName').select();
});
$('#prTemp').addEventListener('input', e => { $('#prTempVal').textContent = Number(e.target.value).toFixed(2); });
$('#prTopP').addEventListener('input', e => { $('#prTopPVal').textContent = Number(e.target.value).toFixed(2); });

$('#presetList').addEventListener('click', e => {
  const item = e.target.closest('.preset-item');
  if (!item) return;
  fillPresetForm(state.presets.find(p => p.id === Number(item.dataset.id)));
});

$('#presetForm').addEventListener('submit', async e => {
  e.preventDefault();
  const body = {
    name: $('#prName').value.trim(),
    system_prompt: $('#prPrompt').value.trim(),
    temperature: Number($('#prTemp').value),
    top_p: Number($('#prTopP').value),
    is_default: $('#prDefault').checked,
  };
  if (!body.name || !body.system_prompt) { toast('Заполни название и промпт', 'error'); return; }
  try {
    const saved = state.presetEditingId
      ? await api(`/api/presets/${state.presetEditingId}`, { method: 'PUT', body })
      : await api('/api/presets', { method: 'POST', body });
    await loadPresets();
    fillPresetForm(state.presets.find(p => p.id === saved.id));
    renderPresetSelect(saved.id);
    syncSessionSettings();
    toast('Пресет сохранён', 'ok');
  } catch (err) { toast(err.message, 'error'); }
});

$('#presetDelete').addEventListener('click', async () => {
  if (!state.presetEditingId) return;
  const p = state.presets.find(x => x.id === state.presetEditingId);
  const yes = await darkConfirm('Удалить пресет?',
    `Пресет «${p?.name}» будет удалён. Чаты, которые его использовали, перейдут на пресет по умолчанию.`,
    { danger: true, okText: 'Удалить' });
  if (!yes) return;
  try {
    await api(`/api/presets/${state.presetEditingId}`, { method: 'DELETE' });
    await loadPresets();
    fillPresetForm(state.presets[0]);
    toast('Пресет удалён', 'ok');
  } catch (err) { toast(err.message, 'error'); }
});

$('#presetReset').addEventListener('click', async () => {
  if (!state.presetEditingId) return;
  const yes = await darkConfirm('Сбросить пресет?',
    'Системный промпт, temperature и top_p вернутся к стандартным значениям DARK. Твои правки этого пресета пропадут.',
    { okText: 'Сбросить', icon: '↺' });
  if (!yes) return;
  try {
    const p = await api(`/api/presets/${state.presetEditingId}/reset`, { method: 'POST' });
    await loadPresets();
    fillPresetForm(p);
    toast('Пресет сброшен', 'ok');
  } catch (err) { toast(err.message, 'error'); }
});

/* ─────────────────────── прочее UI ─────────────────────── */

$('#newChatBtn').addEventListener('click', () => {
  if (state.controller) { toast('Дождись окончания ответа или нажми «Стоп»'); return; }
  newChat();
  closeSidebar();
});
$('#refreshModels').addEventListener('click', async () => { await loadModels(); toast('Список моделей обновлён'); });
el.modelSelect.addEventListener('change', () => {
  el.modelSelect.title = modelTitle(el.modelSelect.value);
  syncSessionSettings();
});
el.presetSelect.addEventListener('change', syncSessionSettings);
el.useMemory.addEventListener('change', () => localStorage.setItem(LS.useMemory, el.useMemory.checked ? '1' : '0'));
el.strictModel.addEventListener('change', () => localStorage.setItem(LS.strictModel, el.strictModel.checked ? '1' : '0'));
el.autoSpeak.addEventListener('change', () => {
  if (el.autoSpeak.checked && !TTS.available) {
    el.autoSpeak.checked = false;
    darkAlert('Озвучка недоступна', 'На сервере не установлен edge-tts (pip install edge-tts).', { icon: '🔇' });
  }
  localStorage.setItem(LS.autoSpeak, el.autoSpeak.checked ? '1' : '0');
  if (el.autoSpeak.checked) toast('Автоозвучка включена: новые ответы DARK будут зачитываться');
  else stopSpeech();
});

function closeSidebar() {
  el.sidebar.classList.remove('open');
  el.backdrop.classList.remove('show');
}
$('#toggleSidebar').addEventListener('click', () => {
  el.sidebar.classList.toggle('open');
  el.backdrop.classList.toggle('show');
});
el.backdrop.addEventListener('click', closeSidebar);

document.addEventListener('keydown', e => {
  if ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.key === 'O' || e.key === 'o' || e.key === 'Щ' || e.key === 'щ')) {
    e.preventDefault();
    $('#newChatBtn').click();
  }
});

/* ─────────────────────── старт ─────────────────────── */

(async function init() {
  el.useMemory.checked = localStorage.getItem(LS.useMemory) !== '0';
  el.strictModel.checked = localStorage.getItem(LS.strictModel) === '1';
  el.autoSpeak.checked = localStorage.getItem(LS.autoSpeak) === '1'; // по умолчанию выключено
  renderWelcome();
  await requireAccess(); // если на сервере задан ACCESS_CODE — сначала код
  initTtsVoices();
  try {
    await Promise.all([loadModels(), loadPresets(), loadSessions(), loadCategories(), refreshMemoryCount()]);
  } catch (e) {
    toast(`Ошибка загрузки: ${e.message}`, 'error');
  }
  const last = localStorage.getItem(LS.lastSession);
  if (last && state.sessions.some(s => s.id === last)) {
    await openSession(last);
  } else {
    newChat();
  }
  setInterval(loadModels, 60000);
})();

/* ─────────────────────── ссылка из сообщения → «Долгая память» ─────────────────────── */

// function, а не const: вызывается из setMessageContent ещё до того, как выполнится конец файла
function linksIn(text) {
  return [...new Set((String(text || '').match(/https?:\/\/[^\s<>"'`\\)\]]+/gi) || [])
    .map(u => u.replace(/[.,;:!?»]+$/, '')).filter(safeHttpUrl))];
}

/** Кнопку «🔗 Ссылку в память» показываем только у сообщений, где есть http(s)-ссылка. */
function refreshLinkButton(node) {
  $('.save-link', node)?.classList.toggle('hidden', !linksIn(node._raw).length);
}

function quickLinkDialog(urls) {
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'dlg-overlay';
    overlay.innerHTML = `
      <form class="dlg-card mem-import-card" role="dialog" aria-modal="true" aria-labelledby="qlTitle" autocomplete="off">
        <div class="dlg-head"><div class="dlg-icon">🔗</div><h3 id="qlTitle">Ссылку в «Долгую память»</h3></div>
        <label class="field"><span>Адрес</span>${urls.length > 1
          ? `<select id="qlUrl">${urls.map(u => `<option>${escapeHtml(u)}</option>`).join('')}</select>`
          : `<input type="url" id="qlUrl" value="${escapeHtml(urls[0])}" maxlength="2048" />`}</label>
        <label class="field"><span>Заголовок</span><input type="text" id="qlTitleIn" maxlength="300" placeholder="Что по ссылке" /></label>
        <label class="field"><span>Заметка</span><textarea id="qlNote" rows="3" maxlength="5000" placeholder="Зачем сохранена"></textarea></label>
        <div class="grid-2 mi-opts">
          <label class="field"><span>Уровень доступа</span><select id="qlScope">${SCOPE_OPTIONS}</select></label>
          <label class="field"><span>Приоритет</span><select id="qlPr">${Array.from({ length: 10 }, (_, i) =>
            `<option ${i + 1 === 5 ? 'selected' : ''}>${i + 1}</option>`).join('')}</select></label>
        </div>
        <div class="dlg-actions">
          <button type="button" class="btn btn-ghost" data-act="cancel">Отмена</button>
          <button type="submit" class="btn btn-primary">Сохранить</button>
        </div>
      </form>`;
    const done = v => { overlay.remove(); document.removeEventListener('keydown', onKey, true); resolve(v); };
    const onKey = e => { if (e.key === 'Escape') { e.stopPropagation(); done(null); } };
    document.addEventListener('keydown', onKey, true);
    $('[data-act="cancel"]', overlay).addEventListener('click', () => done(null));
    overlay.addEventListener('mousedown', e => { if (e.target === overlay) done(null); });
    $('form', overlay).addEventListener('submit', e => {
      e.preventDefault();
      const url = $('#qlUrl', overlay).value.trim();
      if (!safeHttpUrl(url)) { toast('Только http:// или https://', 'error'); return; }
      done({ category: 'link', url, link_title: $('#qlTitleIn', overlay).value.trim(),
             link_note: $('#qlNote', overlay).value.trim(), scope: $('#qlScope', overlay).value,
             priority: Number($('#qlPr', overlay).value) });
    });
    document.body.appendChild(overlay);
    $('#qlTitleIn', overlay).focus();
  });
}

async function quickSaveLink(text) {
  const urls = linksIn(text);
  if (!urls.length) { toast('В сообщении нет http(s)-ссылки', 'error'); return; }
  const body = await quickLinkDialog(urls);
  if (!body) return;
  try {
    await api('/api/memory', { method: 'POST', body });
    toast(`Ссылка сохранена · ${scopeUi(body.scope).slice(0, 2).join(' ')}`, 'ok');
    refreshMemoryCount();
  } catch (e) { toast(e.message, 'error'); }
}
