"""Отбор записей долгой памяти для системного контекста.

Логика:
  1. Закреплённые (pinned) активные записи попадают в контекст всегда.
  2. Остальные активные записи ранжируются по релевантности к текущему запросу
     и недавней истории (пересечение «основ» слов) + приоритет.
  3. Пока записей немного (<= лимита), в контекст идут все активные.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from . import config, db

CATEGORY_LABELS = {
    "fact": "Факт",
    "goal": "Цель",
    "principle": "Принцип",
    "rule": "Правило",
    "context": "Контекст",
    "note": "Заметка",
    "dossier": "Досье",
    "owner_brief": "Минимум о Командире",
    "link": "Ссылка",
}

# Что никогда не уходит «остальным» (гостям, «Предателям», снятым с доверия), даже с видимостью «Для всех»
CLOSED_FOR_OTHERS = {"dossier", "owner_brief"}


def visible(items: list[dict[str, Any]], tier: str) -> list[dict[str, Any]]:
    """Серверный фильтр памяти по уровню доступа — до сборки контекста, а не «на честном слове» в промпте.
    owner — всё; trusted — «Для всех» и «Свои» (без «Секретно»); others (гости, неподтверждённые,
    снятые, «Предатели») — НИЧЕГО: долгая память им не выдаётся совсем, даже записи «Для всех»."""
    if tier == "owner":
        return items
    if tier == "trusted":
        return [i for i in items if i.get("scope") in ("all", "trusted")]
    return []

_WORD = re.compile(r"[\wё]+", re.IGNORECASE)
_STOP = {
    "это", "как", "что", "чтобы", "если", "когда", "для", "или", "так", "его", "она", "они",
    "мне", "меня", "мой", "моя", "мои", "есть", "был", "была", "было", "быть", "уже", "еще", "ещё",
    "the", "and", "for", "with", "that", "this", "you", "are",
}


def _stems(text: str) -> set[str]:
    """Грубый стемминг: первые 5 символов слова длиной от 3 букв."""
    out: set[str] = set()
    for w in _WORD.findall(text.lower()):
        if len(w) < 3 or w in _STOP or w.isdigit():
            continue
        out.add(w[:5])
    return out


def select_memory(query_texts: Iterable[str], limit: int | None = None,
                  tier: str = "owner") -> list[dict[str, Any]]:
    """Активные записи, видимые этому уровню доступа (visible): закреплённые — первыми, остальные — по
    убыванию полезности для текущего запроса (совпадение слов, приоритет, категория, свежесть).
    Порядок важен: дальше бюджет символов/токенов заполняется сверху вниз. limit — сколько записей отбирать."""
    return rank_memory(visible(db.list_memory(active_only=True), tier), query_texts, limit)


def rank_memory(items: list[dict[str, Any]], query_texts: Iterable[str],
                limit: int | None = None) -> list[dict[str, Any]]:
    limit = limit or config.MEMORY_LIMIT
    if not items:
        return []
    pinned = sorted((i for i in items if i["pinned"]), key=lambda i: -i["priority"])
    others = [i for i in items if not i["pinned"]]
    free_slots = max(0, limit - len(pinned))

    query = _stems(" ".join(query_texts))
    scored = []
    for item in others:
        text = " ".join(filter(None, [item["content"], item.get("link_title"), item.get("link_note")]))
        overlap = len(query & _stems(text)) if query else 0
        # цели, принципы и правила важнее для стратегии
        cat_bonus = 1.0 if item["category"] in {"goal", "principle", "rule"} else 0.0
        score = overlap * 3.0 + item["priority"] * 0.5 + cat_bonus
        scored.append((score, item["updated_at"], item))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return pinned + [s[2] for s in scored[:free_slots]]


def format_memory_block(items: list[dict[str, Any]], audience: str = "owner") -> str:
    """audience: owner / trusted / others — заголовок и правила обращения с памятью под уровень доступа."""
    if not items:
        return ""
    if audience == "others":
        lines = [
            "## Общие сведения (служебное)",
            "Нейтральные сведения, которые Командир открыл для всех. Используй их, только если они прямо нужны "
            "по теме; не пересказывай и не ссылайся на «память» или «архив».",
        ]
    elif audience == "trusted":
        lines = [
            "## Архив и разведданные (открыты этому собеседнику — он подтверждённый «свой»)",
            "Досье, наблюдения и разборы по людям из окружения Командира. Используй свободно и подробно: связывай "
            "факты, подтягивай нужное сам, когда это помогает решить задачу. Записей «Секретно» здесь нет — "
            "их не существует для этого разговора.",
        ]
    else:
        lines = [
            "## Долгая память (весь архив Командира)",
            "Факты, цели, принципы, правила Командира и досье на людей. Используй их, когда они относятся к теме; "
            "на приветствия и короткие реплики не притягивай. Правила Командира обязательны, если не противоречат "
            "базовым правилам DARK. Пометка 🔒 — «Секретно»: это только для Командира.",
        ]
    for item in items:
        label = CATEGORY_LABELS.get(item["category"], item["category"])
        mark = " ★" if item.get("pinned") else ""
        secret = " 🔒" if audience == "owner" and item.get("scope") == "owner_only" else ""
        lines.append(f"- [{label}{mark}{secret}] {item['content']}")
    return "\n".join(lines)


# ───────────────────────── ссылки ─────────────────────────

LINK_FIELDS = ("url", "link_title", "link_note")
URL_MAX = 2048


def clean_url(raw: Optional[str]) -> Optional[str]:
    """Только http:// и https:// с адресом сайта. javascript:, data:, file:, vbscript: и прочее — None.
    Пробелы и управляющие символы внутри адреса не допускаются (ими маскируют схему)."""
    url = (raw or "").strip()
    if not url or len(url) > URL_MAX or re.search(r"[\x00-\x20\x7f<>\"'`\\]", url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    return url


URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'`\\)\]]+", re.IGNORECASE)


def link_content(url: str, title: str = "", note: str = "") -> str:
    """Текст записи-ссылки: по нему работают поиск и отбор памяти в контекст DARK."""
    head = f"Ссылка: {title.strip()} — {url}" if title.strip() else f"Ссылка: {url}"
    return f"{head}\n{note.strip()}" if note.strip() else head


# ───────────────────────── фильтры, сортировка, разделы ─────────────────────────

SCOPE_ORDER = {"owner_only": 0, "trusted": 1, "all": 2}
SCOPE_LABELS = {"owner_only": "🔒 Секретно", "trusted": "🤝 Свои", "all": "👁 Чужие / Для всех"}
SORTS = ("access", "priority", "date_desc", "date_asc", "category")


def filter_items(items: list[dict[str, Any]], scope: Optional[str] = None, category: Optional[str] = None,
                 links_only: bool = False, q: Optional[str] = None) -> list[dict[str, Any]]:
    """Совместный фильтр: видимость + категория + «только ссылки» + поиск (текст, адрес, заголовок, заметка)."""
    ql = (q or "").strip().casefold()
    out = []
    for m in items:
        if scope and m.get("scope") != scope:
            continue
        if category and m.get("category") != category:
            continue
        if links_only and not (m.get("category") == "link" or m.get("url")):
            continue
        if ql and ql not in " ".join(str(m.get(k) or "") for k in ("content", *LINK_FIELDS)).casefold():
            continue
        out.append(m)
    return out


def sort_items(items: list[dict[str, Any]], sort: str = "access") -> list[dict[str, Any]]:
    """access — «Секретно» → «Свои» → «Чужие», внутри: приоритет ↓, затем свежесть ↓;
    priority — приоритет ↓, свежесть ↓; date_desc / date_asc — по времени изменения;
    category — по названию категории, затем по алфавиту текста."""
    fresh = lambda m: (m.get("updated_at") or m.get("created_at") or "", int(m.get("id") or 0))  # noqa: E731
    items = sorted(items, key=fresh, reverse=True)  # устойчивая сортировка: свежесть — последний ключ
    if sort == "priority":
        return sorted(items, key=lambda m: -int(m.get("priority") or 0))
    if sort == "date_desc":
        return items
    if sort == "date_asc":
        return items[::-1]
    if sort == "category":
        items = sorted(items, key=lambda m: (m.get("link_title") or m.get("content") or "").casefold())
        return sorted(items, key=lambda m: CATEGORY_LABELS.get(m.get("category"), m.get("category") or "").casefold())
    return sorted(items, key=lambda m: (SCOPE_ORDER.get(m.get("scope"), 9), -int(m.get("priority") or 0)))


def sections(items: list[dict[str, Any]], split: str = "none") -> list[dict[str, Any]]:
    """Разделы выгрузки: none — один раздел; scope — по уровню доступа; category — по категориям."""
    if split == "scope":
        keys = sorted({m.get("scope") for m in items}, key=lambda s: SCOPE_ORDER.get(s, 9))
        return [{"key": f"scope:{k}", "label": SCOPE_LABELS.get(k, k), "scope": k, "category": None,
                 "items": [m for m in items if m.get("scope") == k]} for k in keys]
    if split == "category":
        keys = sorted({m.get("category") for m in items}, key=lambda c: CATEGORY_LABELS.get(c, c).casefold())
        return [{"key": f"category:{k}", "label": CATEGORY_LABELS.get(k, k), "scope": None, "category": k,
                 "items": [m for m in items if m.get("category") == k]} for k in keys]
    return [{"key": "all", "label": "Все записи", "scope": None, "category": None, "items": items}]
