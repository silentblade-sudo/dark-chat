"""Отбор записей долгой памяти для системного контекста.

Логика:
  1. Закреплённые (pinned) активные записи попадают в контекст всегда.
  2. Остальные активные записи ранжируются по релевантности к текущему запросу
     и недавней истории (пересечение «основ» слов) + приоритет.
  3. Пока записей немного (<= лимита), в контекст идут все активные.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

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
}

# Что никогда не уходит «остальным» (гостям, «Предателям», снятым с доверия), даже с видимостью «Для всех»
CLOSED_FOR_OTHERS = {"dossier", "owner_brief"}


def visible(items: list[dict[str, Any]], tier: str) -> list[dict[str, Any]]:
    """Серверный фильтр памяти по уровню доступа — до сборки контекста, а не «на честном слове» в промпте.
    owner — всё; trusted — «Для всех» и «Свои» (без «Секретно»); others — только «Для всех», без досье
    и сведений о Командире."""
    if tier == "owner":
        return items
    if tier == "trusted":
        return [i for i in items if i.get("scope") in ("all", "trusted")]
    return [i for i in items if i.get("scope") == "all" and i.get("category") not in CLOSED_FOR_OTHERS]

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
    """Активные записи, видимые этому уровню доступа (visible), закреплённые — первыми, остальные — по
    релевантности. limit — сколько записей отбирать (у больших облачных моделей — весь доступный архив)."""
    limit = limit or config.MEMORY_LIMIT
    items = visible(db.list_memory(active_only=True), tier)
    if not items:
        return []

    pinned = [i for i in items if i["pinned"]]
    others = [i for i in items if not i["pinned"]]

    free_slots = max(0, limit - len(pinned))
    if len(others) <= free_slots:
        return pinned + others

    query = _stems(" ".join(query_texts))
    scored = []
    for item in others:
        overlap = len(query & _stems(item["content"])) if query else 0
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
