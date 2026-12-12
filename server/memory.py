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
}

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
                  include_private: bool = True) -> list[dict[str, Any]]:
    """include_private=False — только записи «для всех» (scope=all): так память видна друзьям и гостям."""
    limit = limit or config.MEMORY_LIMIT
    items = db.list_memory(active_only=True)
    if not include_private:
        items = [i for i in items if i.get("scope") == "all"]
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
    if not items:
        return ""
    if audience != "owner":
        lines = [
            "## Долгая память (общие сведения и досье, открытые для этого собеседника)",
            "Здесь могут быть записи о текущем собеседнике и о людях из окружения Командира. "
            "Опирайся на них, когда это к месту; на приветствия и короткие реплики не вываливай их целиком.",
        ]
        for item in items:
            label = CATEGORY_LABELS.get(item["category"], item["category"])
            lines.append(f"- [{label}] {item['content']}")
        return "\n".join(lines)
    lines = [
        "## Долгая память (сохранено пользователем между чатами)",
        "Фоновые сведения о пользователе: кто он, цели, принципы, правила. "
        "Используй их, только когда они относятся к теме разговора или пользователь о них спрашивает; "
        "на приветствия и короткие реплики не упоминай их и не делай из них выводов. "
        "Правила пользователя обязательны, если не противоречат базовым правилам DARK.",
    ]
    for item in items:
        label = CATEGORY_LABELS.get(item["category"], item["category"])
        mark = " ★" if item["pinned"] else ""
        lines.append(f"- [{label}{mark}] {item['content']}")
    return "\n".join(lines)
