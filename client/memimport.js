/* DARK чат — разбор JSON-файлов в записи «Долгой памяти».
 * Понимает четыре вида данных:
 *   dark      — выгрузка «Долгой памяти» DARK (format "dark-memory-export"): разделы, отделы, ссылки;
 *   branches  — экспорт «Ветвящиеся заметки» (format "branch-notes-export" или поле departments);
 *   dossier   — досье и профили участников (массив объектов с name и story/status/isTraitor/…);
 *   generic   — всё остальное (строки, объекты с content, items/memories/records, произвольные объекты).
 * Каждая запись: { category, content, priority, scope, auto } — auto=false значит «взять из формы».
 * Подключается до app.js; в Node экспортируется через module.exports (для проверки на файлах).
 */
(function (root) {
  'use strict';

  const MAX = 999000; // сервер принимает до 1 000 000 символов на запись (MEMORY_MAX_CHARS) — запас на «(часть 2/3)»

  const isObj = v => v && typeof v === 'object' && !Array.isArray(v);
  const str = v => (v === null || v === undefined) ? '' : String(v).trim();
  const pick = (o, keys) => { for (const k of keys) { const v = str(o?.[k]); if (v) return v; } return ''; };

  function fmtDate(v) {
    const s = str(v);
    if (!s) return '';
    const dateOnly = s.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (dateOnly) return `${dateOnly[3]}.${dateOnly[2]}.${dateOnly[1]}`;
    const d = new Date(/^\d{10,13}$/.test(s) ? Number(s.length === 10 ? s + '000' : s) : s);
    if (Number.isNaN(d.getTime())) return s;
    const p = n => String(n).padStart(2, '0');
    const time = (d.getHours() || d.getMinutes()) ? ` ${p(d.getHours())}:${p(d.getMinutes())}` : '';
    return `${p(d.getDate())}.${p(d.getMonth() + 1)}.${d.getFullYear()}${time}`;
  }

  /** Длинную запись режем по строкам на части, повторяя заголовок — каждая часть понятна сама по себе. */
  function split(title, body) {
    const full = body ? `${title}\n${body}` : title;
    if (full.length <= MAX) return [full];
    const lines = body.split('\n');
    const chunks = [];
    let cur = '';
    for (let line of lines) {
      while (line.length > MAX - title.length - 40) { // одна гигантская строка
        if (cur) { chunks.push(cur); cur = ''; }
        chunks.push(line.slice(0, MAX - title.length - 40));
        line = line.slice(MAX - title.length - 40);
      }
      if (cur && cur.length + line.length + 1 > MAX - title.length - 40) { chunks.push(cur); cur = ''; }
      cur = cur ? `${cur}\n${line}` : line;
    }
    if (cur) chunks.push(cur);
    return chunks.map((c, i) => `${title} (часть ${i + 1}/${chunks.length})\n${c}`);
  }

  /* ───────── «Ветвящиеся заметки» ───────── */

  const TEXT_KEYS = ['text', 'title', 'content', 'name', 'label', 'note', 'body', 'value'];
  const CHILD_KEYS = ['children', 'branches', 'items', 'notes', 'subnotes', 'nodes'];
  const TIME_KEYS = ['time', 'date', 'createdAt', 'created_at', 'timestamp', 'updatedAt'];
  const INTERPRET = /толкован|разбор|значени|интерпретац|анализ|смысл|к чему|означа/i;

  const childrenOf = n => { for (const k of CHILD_KEYS) if (Array.isArray(n?.[k])) return n[k]; return []; };

  function nodeLines(node, depth, acc) {
    const text = isObj(node) ? pick(node, TEXT_KEYS) : str(node);
    const time = isObj(node) ? fmtDate(pick(node, TIME_KEYS)) : '';
    const tags = isObj(node) && Array.isArray(node.tags) ? node.tags.map(t => '#' + str(isObj(t) ? pick(t, TEXT_KEYS) : t)).filter(t => t.length > 1) : [];
    const extra = isObj(node) ? pick(node, ['interpretation', 'analysis', 'meaning', 'comment', 'description']) : '';
    if (extra) acc.interpret = true;
    if (INTERPRET.test(text) && depth > 0) acc.interpret = true;
    const pad = '  '.repeat(Math.max(0, depth - 1));
    if (depth > 0 && (text || extra)) {
      const head = text.split('\n');
      acc.lines.push(`${pad}— ${head[0]}${time ? ` (${time})` : ''}${tags.length ? ' ' + tags.join(' ') : ''}`);
      head.slice(1).forEach(l => l.trim() && acc.lines.push(`${pad}  ${l}`));
      if (extra) acc.lines.push(`${pad}  Толкование: ${extra}`);
    }
    childrenOf(node).forEach(ch => nodeLines(ch, depth + 1, acc));
  }

  function departmentsOf(data) {
    const deps = data.departments;
    const labels = {};
    (Array.isArray(data.sections) ? data.sections : []).forEach(s => { if (isObj(s) && s.id) labels[s.id] = pick(s, ['label', 'name', 'title']); });
    if (isObj(deps)) return Object.entries(deps).map(([k, v]) => [labels[k] || k, Array.isArray(v) ? v : childrenOf(v)]);
    if (Array.isArray(deps)) return deps.map((d, i) => [pick(d, ['label', 'name', 'title']) || labels[d?.id] || `Раздел ${i + 1}`, childrenOf(d)]);
    return [];
  }

  function parseBranches(data) {
    const out = [];
    for (const [section, nodes] of departmentsOf(data)) {
      for (const node of nodes || []) {
        const text = isObj(node) ? pick(node, TEXT_KEYS) : str(node);
        if (!text && !childrenOf(node).length) continue;
        const time = isObj(node) ? fmtDate(pick(node, TIME_KEYS)) : '';
        const [first, ...rest] = (text || '(без названия)').split('\n');
        const acc = { lines: rest.filter(l => l.trim()), interpret: false };
        const tags = isObj(node) && Array.isArray(node.tags) ? node.tags.map(t => '#' + str(isObj(t) ? pick(t, TEXT_KEYS) : t)).filter(t => t.length > 1) : [];
        if (tags.length) acc.lines.unshift(`Теги: ${tags.join(' ')}`);
        const extra = isObj(node) ? pick(node, ['interpretation', 'analysis', 'meaning', 'comment', 'description']) : '';
        if (extra) { acc.lines.push(`Толкование: ${extra}`); acc.interpret = true; }
        childrenOf(node).forEach(ch => nodeLines(ch, 1, acc));
        const title = `[${section}] ${first.slice(0, 160)}${time ? ` · ${time}` : ''}`;
        const priority = acc.interpret ? 6 : 5;
        for (const content of split(title, acc.lines.join('\n'))) {
          out.push({ category: 'note', content, priority, scope: 'owner_only', auto: true, key: title, section });
        }
      }
    }
    return out;
  }

  /* ───────── досье и профили ───────── */

  const DOSSIER_KEYS = ['story', 'status', 'isTraitor', 'traitorReason', 'neutralNote', 'place', 'birthDate',
    'accepted', 'telegram', 'phone', 'role'];
  const KNOWN = new Set(['name', 'id', 'content', ...DOSSIER_KEYS]);
  const STATUS_RU = { traitor: 'Предатель', active: 'Свой (активный)', neutral: 'Нейтрал', friend: 'Свой',
    enemy: 'Враг', inactive: 'Неактивный', left: 'Ушёл', banned: 'Изгнан' };

  const looksLikeDossier = arr => Array.isArray(arr) && arr.length > 0 &&
    arr.filter(o => isObj(o) && str(o.name) && DOSSIER_KEYS.some(k => k in o)).length >= Math.ceil(arr.length * 0.6);

  function dossierList(data) {
    if (looksLikeDossier(data)) return data;
    if (isObj(data)) {
      for (const k of ['profiles', 'people', 'members', 'participants', 'dossiers', 'users', 'persons', 'items']) {
        if (looksLikeDossier(data[k])) return data[k];
      }
    }
    return null;
  }

  function parseDossier(list) {
    return list.filter(isObj).filter(p => str(p.name)).map(p => {
      const traitor = p.isTraitor === true || str(p.status).toLowerCase() === 'traitor';
      const statusRaw = str(p.status).toLowerCase();
      const status = traitor ? 'Предатель' : (STATUS_RU[statusRaw] || str(p.status) || '');
      const lines = [];
      if (status) lines.push(`Статус: ${status}${traitor && str(p.traitorReason) ? ` — причина: ${str(p.traitorReason)}` : ''}`);
      if (!traitor && str(p.traitorReason)) lines.push(`Причина статуса: ${str(p.traitorReason)}`);
      if (str(p.neutralNote)) lines.push(`${statusRaw === 'neutral' ? 'Почему нейтрал' : 'Пометка'}: ${str(p.neutralNote)}`);
      if (str(p.role) || str(p.content)) lines.push(`Роль / описание: ${[str(p.role), str(p.content)].filter(Boolean).join('; ')}`);
      const facts = [['Место', p.place], ['Дата рождения', p.birthDate], ['Принят', p.accepted]]
        .filter(([, v]) => str(v)).map(([k, v]) => `${k}: ${k === 'Место' ? str(v) : fmtDate(v)}`);
      if (facts.length) lines.push(facts.join('; '));
      const contacts = [['Telegram', p.telegram], ['тел.', p.phone]].filter(([, v]) => str(v)).map(([k, v]) => `${k} ${str(v)}`);
      if (contacts.length) lines.push(`Контакты: ${contacts.join(', ')}`);
      Object.entries(p).forEach(([k, v]) => {
        if (KNOWN.has(k) || v === null || v === '' || v === false) return;
        lines.push(`${k}: ${typeof v === 'object' ? JSON.stringify(v) : str(v)}`);
      });
      if (str(p.story)) lines.push(`История: ${str(p.story)}`);
      const title = `Досье: ${str(p.name)}`;
      return split(title, lines.join('\n')).map(content => ({
        category: 'dossier', content, priority: traitor ? 8 : 7, scope: 'trusted', auto: true,
        key: title, traitor, section: 'Досье',
      }));
    }).flat();
  }

  /* ───────── прочие JSON ───────── */

  const CATS = ['fact', 'goal', 'principle', 'rule', 'context', 'note', 'dossier', 'owner_brief', 'link'];
  // отдел (видимость) из файла: наши значения и человеческие названия
  const SCOPE_ALIAS = { all: 'all', public: 'all', 'чужие': 'all', 'для всех': 'all', trusted: 'trusted', svoi: 'trusted',
    'свои': 'trusted', owner_only: 'owner_only', private: 'owner_only', secret: 'owner_only', 'секретно': 'owner_only' };
  const scopeOf = v => SCOPE_ALIAS[str(v).toLowerCase()];

  function flatten(v, prefix = '', lines = [], depth = 0) {
    if (depth > 6) return lines;
    if (Array.isArray(v)) {
      v.forEach((x, i) => (isObj(x) || Array.isArray(x)) ? flatten(x, `${prefix}${prefix ? ' › ' : ''}${i + 1}`, lines, depth + 1)
        : str(x) && lines.push(`${prefix ? prefix + ': ' : '— '}${str(x)}`));
    } else if (isObj(v)) {
      Object.entries(v).forEach(([k, x]) => (isObj(x) || Array.isArray(x)) ? flatten(x, `${prefix}${prefix ? ' › ' : ''}${k}`, lines, depth + 1)
        : (str(x) || x === false || x === 0) && lines.push(`${prefix ? prefix + ' › ' : ''}${k}: ${str(x)}`));
    } else if (str(v)) lines.push(str(v));
    return lines;
  }

  function objRecord(o, fallbackTitle) {
    const url = pick(o, ['url', 'href', 'link']);
    if (/^https?:\/\//i.test(url) && !pick(o, ['content', 'text', 'memory', 'body'])) {
      const rec = { category: 'link', content: '', url, link_title: pick(o, ['link_title', 'title', 'name', 'label']),
                    link_note: pick(o, ['link_note', 'note', 'description', 'comment']), auto: false };
      const pr = Number(o.priority);
      if (pr >= 1 && pr <= 10) rec.priority = Math.round(pr);
      if (scopeOf(o.scope || o.visibility || o.access)) rec.scope = scopeOf(o.scope || o.visibility || o.access);
      return rec;
    }
    const content = pick(o, ['content', 'text', 'memory', 'note', 'value', 'body', 'description']);
    if (content) {
      const title = pick(o, ['title', 'name', 'label', 'heading']);
      const rec = { content: title && !content.startsWith(title) ? `${title}\n${content}` : content, auto: false };
      if (CATS.includes(o.category)) rec.category = o.category;
      const pr = Number(o.priority);
      if (pr >= 1 && pr <= 10) rec.priority = Math.round(pr);
      if (o.pinned === true) rec.pinned = true;
      if (scopeOf(o.scope || o.visibility || o.access)) rec.scope = scopeOf(o.scope || o.visibility || o.access);
      return rec;
    }
    const title = pick(o, ['title', 'name', 'label', 'id']) || fallbackTitle;
    const body = flatten(o).join('\n');
    return body ? { content: title ? `${title}\n${body}` : body, auto: false } : null;
  }

  function parseGeneric(data, fileName) {
    let list = data;
    if (isObj(data)) {
      for (const k of ['memory', 'memories', 'items', 'records', 'notes', 'entries', 'data']) {
        if (Array.isArray(data[k])) { list = data[k]; break; }
      }
    }
    const recs = [];
    if (Array.isArray(list)) {
      list.forEach((x, i) => {
        if (isObj(x)) { const r = objRecord(x, ''); if (r) recs.push(r); }
        else if (Array.isArray(x)) { const b = flatten(x).join('\n'); if (b) recs.push({ content: b, auto: false }); }
        else if (str(x)) recs.push({ content: str(x), auto: false });
      });
    } else if (isObj(list)) {
      const whole = flatten(list).join('\n');
      if (whole.length <= MAX) {
        if (whole) recs.push({ content: `${fileName}\n${whole}`, auto: false });
      } else {
        Object.entries(list).forEach(([k, v]) => {
          const body = (isObj(v) || Array.isArray(v)) ? flatten(v).join('\n') : str(v);
          if (body) recs.push({ content: `${k}\n${body}`, auto: false });
        });
      }
    } else if (str(list)) recs.push({ content: str(list), auto: false });
    return recs.flatMap(r => {
      if (r.url) return [{ ...r, key: r.url }];
      const [first, ...rest] = r.content.split('\n');
      return split(first.slice(0, 200), rest.join('\n')).map(content => ({ ...r, content, key: first.slice(0, 200) }));
    });
  }

  /* ───────── вход ───────── */

  const KIND_LABEL = { dark: 'Выгрузка «Долгой памяти» DARK', branches: '«Ветвящиеся заметки»',
    dossier: 'Досье и профили', generic: 'Произвольный JSON' };

  /** Выгрузка DARK: каждая запись сохраняет отдел, категорию, приоритет и поля ссылки; раздел — для предпросмотра. */
  function parseDark(data) {
    return data.sections.filter(isObj).flatMap(sec => (Array.isArray(sec.items) ? sec.items : []).filter(isObj).map(i => {
      const rec = { category: CATS.includes(i.category) ? i.category : 'note', content: str(i.content),
                    priority: Number(i.priority) >= 1 && Number(i.priority) <= 10 ? Math.round(Number(i.priority)) : 5,
                    scope: scopeOf(i.scope) || scopeOf(sec.scope) || 'owner_only', pinned: i.pinned === true, auto: true,
                    section: str(sec.label) || str(sec.key) || 'Раздел' };
      if (str(i.url)) Object.assign(rec, { url: str(i.url), link_title: str(i.link_title), link_note: str(i.link_note) });
      rec.key = rec.url || rec.content.split('\n', 1)[0];
      return rec;
    })).filter(r => r.content || r.url);
  }

  function parse(data, fileName = 'файл') {
    if (isObj(data) && data.format === 'dark-memory-export' && Array.isArray(data.sections)) {
      return { kind: 'dark', label: KIND_LABEL.dark, records: parseDark(data) };
    }
    if (isObj(data) && (data.format === 'branch-notes-export' || 'departments' in data)) {
      return { kind: 'branches', label: KIND_LABEL.branches, records: parseBranches(data) };
    }
    const people = dossierList(data);
    if (people) return { kind: 'dossier', label: KIND_LABEL.dossier, records: parseDossier(people) };
    return { kind: 'generic', label: KIND_LABEL.generic, records: parseGeneric(data, fileName) };
  }

  const api = { parse, KIND_LABEL };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.MemImport = api;
})(typeof window !== 'undefined' ? window : globalThis);
