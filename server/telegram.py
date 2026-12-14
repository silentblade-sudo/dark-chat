"""Вход с разных устройств: одноразовый код в Telegram.

Код уходит только в чат, привязанный к профилю: Командиру — OWNER_TELEGRAM_CHAT_ID, «своему» — чат, который
привязал Командир (people.telegram_chat_id). Имя или роль без кода из этого чата ничего не дают.

Защита: код из 6 цифр живёт OTP_TTL секунд, повторная отправка — не чаще OTP_RESEND_SECONDS, после
OTP_MAX_ATTEMPTS неверных вводов код сгорает. В памяти сервера хранится только хэш кода.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from typing import Any, Optional

import httpx

from . import config, db

log = logging.getLogger("dark_chat.telegram")

OWNER_ALIASES = {"командир", "silent blade", "owner", "сб", "sb"}


def enabled() -> bool:
    return bool(config.TELEGRAM_BOT_TOKEN)


def _url(method: str) -> str:
    return f"{config.TELEGRAM_API_BASE}/bot{config.TELEGRAM_BOT_TOKEN}/{method}"


def _client() -> httpx.AsyncClient:
    proxy = config.TELEGRAM_PROXY or config.CLOUD_PROXY or None
    return httpx.AsyncClient(proxy=proxy, timeout=httpx.Timeout(20.0, connect=10.0))


def _safe(e: BaseException) -> str:
    """Текст ошибки без токена бота (он есть в URL запроса)."""
    text = str(e)
    if config.TELEGRAM_BOT_TOKEN:
        text = text.replace(config.TELEGRAM_BOT_TOKEN, "<token>")
    return text[:200]


async def send(chat_id: str, text: str) -> tuple[bool, str]:
    if not enabled():
        return False, "Telegram-бот не настроен (TELEGRAM_BOT_TOKEN)"
    try:
        async with _client() as c:
            r = await c.post(_url("sendMessage"), json={"chat_id": chat_id, "text": text,
                                                        "disable_web_page_preview": True})
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code == 200 and data.get("ok"):
            return True, ""
        desc = str(data.get("description") or f"HTTP {r.status_code}")
        if "chat not found" in desc.lower() or "blocked" in desc.lower():
            desc += " — человек должен сам написать боту /start"
        return False, desc
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Telegram: не отправлено: %s", _safe(e))
        return False, "нет связи с Telegram (задай TELEGRAM_PROXY, если он заблокирован)"


async def recent_chats() -> list[dict[str, Any]]:
    """Кто недавно писал боту — чтобы Командир привязал чат к профилю «своего» без ручного поиска chat_id."""
    if not enabled():
        return []
    try:
        async with _client() as c:
            r = await c.get(_url("getUpdates"), params={"limit": 100, "timeout": 0})
        updates = r.json().get("result") or []
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Telegram getUpdates: %s", _safe(e))
        return []
    seen: dict[str, dict[str, Any]] = {}
    for u in updates:
        msg = u.get("message") or u.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") != "private" or "id" not in chat:
            continue
        name = " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or chat.get("title") or ""
        seen[str(chat["id"])] = {"chat_id": str(chat["id"]), "name": name,
                                 "username": chat.get("username") or "", "text": (msg.get("text") or "")[:40]}
    return list(seen.values())[::-1]


# ───────────────────────── одноразовые коды ─────────────────────────

_otp: dict[str, dict[str, Any]] = {}  # профиль → {hash, expires, attempts, sent_at}


def _hash(profile: str, code: str) -> str:
    return hashlib.sha256(f"otp|{profile}|{code}".encode()).hexdigest()


def find_profile(who: str) -> Optional[dict[str, Any]]:
    """Профиль, на который просят код: Командир или подтверждённый «свой» с привязанным Telegram."""
    key = " ".join((who or "").split()).casefold()
    if not key:
        return None
    if key in OWNER_ALIASES or key == config.OWNER_NAME.casefold():
        if not config.OWNER_TELEGRAM_CHAT_ID:
            return None
        return {"profile": "owner", "role": "owner", "user_id": "owner", "user_name": config.OWNER_NAME,
                "chat_id": config.OWNER_TELEGRAM_CHAT_ID}
    for p in db.list_people():
        if p["name"].casefold() == key and p["status"] == "trusted" and p.get("telegram_chat_id"):
            return {"profile": p["user_id"], "role": "friend", "user_id": p["user_id"], "user_name": p["name"],
                    "chat_id": p["telegram_chat_id"]}
    return None


async def request_code(who: str) -> tuple[bool, str]:
    """Отправляет код. Ответ наружу всегда одинаковый (не выдаём, есть ли такой профиль),
    второе значение — причина для журнала сервера."""
    prof = find_profile(who)
    if prof is None:
        return False, "профиль не найден или Telegram не привязан"
    now = time.time()
    old = _otp.get(prof["profile"])
    if old and now - old["sent_at"] < config.OTP_RESEND_SECONDS:
        return False, "слишком частый запрос кода"
    code = f"{secrets.randbelow(10 ** 6):06d}"
    _otp[prof["profile"]] = {"hash": _hash(prof["profile"], code), "expires": now + config.OTP_TTL,
                             "attempts": 0, "sent_at": now}
    minutes = max(1, config.OTP_TTL // 60)
    ok, why = await send(prof["chat_id"], f"DARK · код входа: {code}\nДействует {minutes} мин. "
                                          "Если входишь не ты — никому его не сообщай.")
    if not ok:
        _otp.pop(prof["profile"], None)
    return ok, why


def verify_code(who: str, code: str) -> Optional[dict[str, Any]]:
    """Профиль при верном коде (код сразу сгорает), иначе None. Попытки ограничены."""
    prof = find_profile(who)
    if prof is None:
        return None
    rec = _otp.get(prof["profile"])
    if not rec or rec["expires"] < time.time():
        _otp.pop(prof["profile"], None)
        return None
    rec["attempts"] += 1
    if hmac.compare_digest(rec["hash"], _hash(prof["profile"], (code or "").strip())):
        _otp.pop(prof["profile"], None)
        return prof
    if rec["attempts"] >= config.OTP_MAX_ATTEMPTS:
        _otp.pop(prof["profile"], None)  # перебор — код сгорает, нужен новый
    return None
