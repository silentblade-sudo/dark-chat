"""Кто сейчас пишет DARK: Командир (ACCESS_CODE), «свой» (именной код) или гость (общий гостевой код + имя).

Код (и имя гостя) клиент присылает в каждом запросе заголовками X-Access-Code и X-User-Name
(имя — в URL-кодировке). Пользователь определяется в AccessCodeGuard (server/main.py) и кладётся
в контекстную переменную CURRENT_USER — её читают эндпоинты и сборка системного промпта.
"""
from __future__ import annotations

import contextvars
import hashlib
import hmac
import re
import secrets
import time
from typing import Any, Optional
from urllib.parse import unquote

from . import config, db

ROLES = ("owner", "friend", "guest")
ROLE_LABELS = {"owner": "Командир", "friend": "Свой", "guest": "Гость"}
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без похожих O/0, I/1


def owner_user() -> dict[str, Any]:
    return {"role": "owner", "user_id": "owner", "user_name": config.OWNER_NAME}


ANONYMOUS = {"role": "guest", "user_id": "anonymous", "user_name": ""}
# по умолчанию — никто: права Командира даёт только AccessCodeGuard (код Командира или локальный режим без кода)
CURRENT_USER: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("dark_user", default=ANONYMOUS)


def current_user() -> dict[str, Any]:
    return CURRENT_USER.get()


def is_owner(user: Optional[dict[str, Any]] = None) -> bool:
    return (user or current_user()).get("role") == "owner"


def clean_name(raw: str) -> str:
    """Имя для интерфейса и промпта: одна строка, без служебных символов, до 40 знаков."""
    name = re.sub(r"[\x00-\x1f<>\[\]{}`#*_|\\]", " ", unquote(raw or ""))
    return " ".join(name.split())[:40].strip()


def headers_of(scope_headers: list[tuple[bytes, bytes]]) -> tuple[Optional[str], str]:
    code, name = None, ""
    for k, v in scope_headers:
        if k == b"x-access-code":
            code = v.decode("utf-8", errors="replace").strip()
        elif k == b"authorization" and code is None:
            val = v.decode("utf-8", errors="replace")
            if val.lower().startswith("bearer "):
                code = val[7:].strip()
        elif k == b"x-user-name":
            name = v.decode("latin-1", errors="replace")
    return code, clean_name(name)


def _same(a: str, b: str) -> bool:
    # сравнение за постоянное время — по скорости ответа код не подобрать
    return hmac.compare_digest(hashlib.sha256(a.encode()).digest(), hashlib.sha256(b.encode()).digest())


# коды друзей/гостей лежат в БД (в облаке — Firebase): кэшируем, чтобы не ходить в базу на каждый запрос
_cache: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}
_CACHE_TTL = 30.0


def invalidate_cache() -> None:
    _cache.clear()


def _lookup(code: str) -> Optional[dict[str, Any]]:
    if not CODE_RE.match(code):
        return None
    hit = _cache.get(code)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL:
        return hit[1]
    rec = db.get_access_code(code)
    _cache[code] = (time.monotonic(), rec)
    return rec


def guest_id(code: str, name: str) -> str:
    """Один и тот же гость (тот же код и имя) снова видит свои чаты."""
    return "guest-" + hashlib.sha256(f"{code}|{name.lower()}".encode()).hexdigest()[:12]


def resolve(code: Optional[str], name: str) -> tuple[Optional[dict[str, Any]], str]:
    """(пользователь, статус). Статус: ok | no_code | bad_code | need_name."""
    if not config.ACCESS_CODE:
        return owner_user(), "ok"  # локальный режим без кода — как раньше, один хозяин
    if not code:
        return None, "no_code"
    if _same(code, config.ACCESS_CODE):
        return owner_user(), "ok"
    rec = _lookup(code)
    if rec is None:
        return None, "bad_code"
    if rec["role"] == "friend":
        return {"role": "friend", "user_id": rec["user_id"], "user_name": rec["user_name"] or "Свой"}, "ok"
    if not name:
        return None, "need_name"
    # даже «Silent Blade» с гостевым кодом остаётся гостем
    return {"role": "guest", "user_id": guest_id(code, name), "user_name": name}, "ok"


def new_code(prefix: str = "") -> str:
    body = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
    prefix = re.sub(r"[^A-Za-z0-9]", "", prefix)[:8].upper()
    return f"{prefix}-{body}" if prefix else body


def new_user_id() -> str:
    return "u-" + secrets.token_hex(5)
