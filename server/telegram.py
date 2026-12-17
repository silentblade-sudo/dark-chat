"""Вход с разных устройств: одноразовый код в Telegram.

Командир: код из 6 цифр уходит на OWNER_TELEGRAM_CHAT_ID.
«Свой»: сначала общее кодовое слово TRUSTED_CODEWORD (знает только сервер). Затем код тоже уходит
Командиру, с полным отчётом о попытке: имя, привязанный Telegram, устройство, браузер, IP, время, новое или
известное устройство, результат проверки кодового слова. Под отчётом — кнопки «Одобрить» / «Отклонить».
При TRUSTED_LOGIN_APPROVAL=1 (по умолчанию) код начинает работать только после одобрения; одобрённый код
приходит «своему» в его привязанный Telegram (если чат привязан) — иначе Командир передаёт его сам.
Отклонённая попытка сразу сжигает код и засчитывается в общий лимит неверных попыток этого IP.

Защита: код живёт OTP_TTL секунд, повторная отправка — не чаще OTP_RESEND_SECONDS, после OTP_MAX_ATTEMPTS
неверных вводов код сгорает. В памяти сервера хранится только хэш кода.

Нажатия кнопок бот получает либо через webhook (TELEGRAM_WEBHOOK_BASE; на Render — RENDER_EXTERNAL_URL,
сервер сам вызывает setWebhook), либо опросом getUpdates (локально, TELEGRAM_POLLING=1).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx

from . import config, db

log = logging.getLogger("dark_chat.telegram")

OWNER_ALIASES = {"командир", "silent blade", "owner", "сб", "sb"}


def enabled() -> bool:
    return bool(config.TELEGRAM_BOT_TOKEN)


def _url(method: str) -> str:
    return f"{config.TELEGRAM_API_BASE}/bot{config.TELEGRAM_BOT_TOKEN}/{method}"


def _client(timeout: float = 20.0) -> httpx.AsyncClient:
    proxy = config.TELEGRAM_PROXY or config.CLOUD_PROXY or None
    return httpx.AsyncClient(proxy=proxy, timeout=httpx.Timeout(timeout, connect=10.0))


def _safe(e: BaseException) -> str:
    """Текст ошибки без токена бота (он есть в URL запроса)."""
    text = str(e)
    if config.TELEGRAM_BOT_TOKEN:
        text = text.replace(config.TELEGRAM_BOT_TOKEN, "<token>")
    return text[:200]


async def call(method: str, payload: dict[str, Any]) -> tuple[bool, Any]:
    """Вызов Bot API: (ok, result) или (False, текст ошибки без токена)."""
    if not enabled():
        return False, "Telegram-бот не настроен (TELEGRAM_BOT_TOKEN)"
    try:
        async with _client() as c:
            r = await c.post(_url(method), json=payload)
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code == 200 and data.get("ok"):
            return True, data.get("result")
        desc = str(data.get("description") or f"HTTP {r.status_code}")
        if "chat not found" in desc.lower() or "blocked" in desc.lower():
            desc += " — человек должен сам написать боту /start"
        return False, desc
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Telegram %s: %s", method, _safe(e))
        return False, "нет связи с Telegram (задай TELEGRAM_PROXY, если он заблокирован)"


async def send(chat_id: str, text: str, buttons: Optional[list[list[dict[str, str]]]] = None) -> tuple[bool, str]:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    ok, res = await call("sendMessage", payload)
    if ok:
        return True, str((res or {}).get("message_id") or "")
    return False, str(res)


# ───────────────────────── кто писал боту ─────────────────────────

_recent: dict[str, dict[str, Any]] = {}  # chat_id → {name, username, text}; копит обработчик обновлений


def _remember_chat(msg: dict[str, Any]) -> None:
    chat = msg.get("chat") or {}
    if chat.get("type") != "private" or "id" not in chat:
        return
    name = " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or chat.get("title") or ""
    _recent.pop(str(chat["id"]), None)
    _recent[str(chat["id"])] = {"chat_id": str(chat["id"]), "name": name, "username": chat.get("username") or "",
                                "text": (msg.get("text") or "")[:40]}
    while len(_recent) > 100:
        _recent.pop(next(iter(_recent)))


async def recent_chats() -> list[dict[str, Any]]:
    """Кто недавно писал боту — чтобы Командир привязал чат к профилю «своего» без ручного поиска chat_id."""
    if not enabled():
        return []
    if not _poller_running and not webhook_url():  # обработчик обновлений не запущен — спросим сами
        ok, updates = await call("getUpdates", {"limit": 100, "timeout": 0})
        for u in (updates or []) if ok else []:
            _remember_chat(u.get("message") or u.get("edited_message") or {})
    return list(_recent.values())[::-1]


# ───────────────────────── профили ─────────────────────────

def is_owner_alias(who: str) -> bool:
    key = " ".join((who or "").split()).casefold()
    return bool(key) and (key in OWNER_ALIASES or key == config.OWNER_NAME.casefold())


def find_profile(who: str) -> Optional[dict[str, Any]]:
    """Профиль, на который просят код: Командир или подтверждённый «свой» (не «Предатель»)."""
    key = " ".join((who or "").split()).casefold()
    if not key:
        return None
    if is_owner_alias(who):
        if not config.OWNER_TELEGRAM_CHAT_ID:
            return None
        return {"profile": "owner", "role": "owner", "user_id": "owner", "user_name": config.OWNER_NAME,
                "chat_id": config.OWNER_TELEGRAM_CHAT_ID, "own_chat": config.OWNER_TELEGRAM_CHAT_ID}
    from . import auth  # здесь, чтобы не было циклического импорта
    for p in db.list_people():
        if p["name"].casefold() == key and p["status"] == "trusted" and not auth._is_traitor(p["name"]):
            return {"profile": p["user_id"], "role": "friend", "user_id": p["user_id"], "user_name": p["name"],
                    "chat_id": config.OWNER_TELEGRAM_CHAT_ID, "own_chat": p.get("telegram_chat_id") or ""}
    return None


def device_label(ua: str) -> str:
    ua = ua or ""
    os_ = next((n for k, n in (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Windows", "Windows"),
                               ("Mac OS", "macOS"), ("Linux", "Linux")) if k in ua), "устройство")
    br = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("YaBrowser", "Яндекс"), ("Firefox", "Firefox"),
                               ("Chrome", "Chrome"), ("Safari", "Safari")) if k in ua), "браузер")
    return f"{os_} · {br}"


def known_device(user_id: str, ua: str) -> bool:
    label = device_label(ua)
    try:
        return any(s["user_id"] == user_id and device_label(s.get("device") or "") == label
                   for s in db.list_auth_sessions())
    except Exception:  # noqa: BLE001 — отчёт не должен ронять вход
        return False


def now_text() -> str:
    ts = datetime.now(timezone.utc)
    if config.NOTIFY_TZ:
        try:
            from zoneinfo import ZoneInfo
            return ts.astimezone(ZoneInfo(config.NOTIFY_TZ)).strftime(f"%d.%m.%Y %H:%M:%S ({config.NOTIFY_TZ})")
        except Exception:  # noqa: BLE001 — нет базы часовых поясов: покажем UTC
            pass
    return ts.strftime("%d.%m.%Y %H:%M:%S UTC")


def report(title: str, who: str, ctx: dict[str, Any], codeword: str, extra: str = "") -> str:
    """Отчёт Командиру о попытке входа — максимум контекста, без секретов (кодовое слово не пишем)."""
    lines = [title, f"Кто: {who}"]
    if ctx.get("tg"):
        lines.append(f"Telegram: {ctx['tg']}")
    lines += [f"Устройство: {device_label(ctx.get('ua') or '')}",
              f"Браузер (UA): {(ctx.get('ua') or 'не передан')[:160]}",
              f"IP: {ctx.get('ip') or '?'}",
              f"Время: {now_text()}"]
    if "known" in ctx:
        lines.append("Устройство: " + ("известное (уже входил с такого)" if ctx["known"] else "НОВОЕ"))
    lines.append(f"Кодовое слово: {codeword}")
    if extra:
        lines.append(extra)
    return "\n".join(lines)


# ───────────────────────── одноразовые коды ─────────────────────────

# профиль → {hash, expires, attempts, sent_at, status, rid, ip, who, own_chat, code?}
_otp: dict[str, dict[str, Any]] = {}
# вызывается при отклонении попытки Командиром (main кладёт сюда auth.LIMITER.fail по IP)
on_reject: Optional[Callable[[str], Any]] = None


def _hash(profile: str, code: str) -> str:
    return hashlib.sha256(f"otp|{profile}|{code}".encode()).hexdigest()


def codeword_ok(codeword: Optional[str]) -> bool:
    if not config.TRUSTED_CODEWORD:
        return False  # кодовое слово не задано — вход «своих» закрыт
    return hmac.compare_digest(hashlib.sha256((codeword or "").strip().casefold().encode()).digest(),
                               hashlib.sha256(config.TRUSTED_CODEWORD.strip().casefold().encode()).digest())


async def request_code(who: str, codeword: Optional[str] = None,
                       ctx: Optional[dict[str, Any]] = None) -> tuple[bool, str]:
    """Отправляет код. Наружу ответ одинаковый (не выдаём, есть ли профиль); второе значение — причина:
    sent | bad_codeword | unknown | throttled | not_configured | send_failed."""
    ctx = ctx or {}
    owner_chat = config.OWNER_TELEGRAM_CHAT_ID
    if is_owner_alias(who):
        prof = find_profile(who)
        if prof is None:
            return False, "not_configured"
    else:
        if not owner_chat:
            return False, "not_configured"
        if not codeword_ok(codeword):
            await send(owner_chat, report("⚠️ DARK · попытка входа «своего» ОТКЛОНЕНА", who or "—", ctx,
                                          "❌ неверное" if config.TRUSTED_CODEWORD else "❌ не задано на сервере"))
            return False, "bad_codeword"
        prof = find_profile(who)
        if prof is None:
            await send(owner_chat, report("⚠️ DARK · кодовое слово верное, но такого «своего» нет", who or "—",
                                          ctx, "✅ верное", "Код не отправлен: профиль не найден, снят или «Предатель»."))
            return False, "unknown"
    now = time.time()
    old = _otp.get(prof["profile"])
    if old and now - old["sent_at"] < config.OTP_RESEND_SECONDS:
        return False, "throttled"
    code = f"{secrets.randbelow(10 ** 6):06d}"
    rid = secrets.token_hex(4)
    friend = prof["role"] == "friend"
    rec = {"hash": _hash(prof["profile"], code), "expires": now + config.OTP_TTL, "attempts": 0, "sent_at": now,
           "status": "pending" if friend and config.TRUSTED_LOGIN_APPROVAL else "approved", "rid": rid,
           "ip": ctx.get("ip") or "", "who": prof["user_name"], "own_chat": prof.get("own_chat") or ""}
    if friend and rec["own_chat"]:
        rec["code"] = code  # чтобы после одобрения переслать «своему» в его Telegram
    _otp[prof["profile"]] = rec
    minutes = max(1, config.OTP_TTL // 60)
    if friend:
        known = known_device(prof["user_id"], ctx.get("ua") or "")
        text = report("🔐 DARK · запрос входа «своего»", prof["user_name"],
                      {**ctx, "tg": prof["own_chat"] or "не привязан", "known": known}, "✅ верное",
                      f"Код входа: {code} (действует {minutes} мин.)\n"
                      + ("Код заработает только после «Одобрить»." if rec["status"] == "pending"
                         else "Код уже активен — «Отклонить» сожжёт его.")
                      + f"\nКоманды: /approve {rid} · /reject {rid}")
        buttons = [[{"text": "✅ Одобрить", "callback_data": f"ok:{rid}"},
                    {"text": "⛔ Отклонить", "callback_data": f"no:{rid}"}]]
        ok, why = await send(owner_chat, text, buttons)
    else:
        ok, why = await send(prof["chat_id"], f"DARK · код входа Командира: {code}\nДействует {minutes} мин. "
                                              "Если входишь не ты — никому его не сообщай.\n\n"
                             + report("Запрос:", config.OWNER_NAME, ctx, "не требуется"))
    if not ok:
        _otp.pop(prof["profile"], None)
        return False, "send_failed"
    rec["message_id"] = why
    return True, "sent"


def verify_code(who: str, code: str) -> tuple[Optional[dict[str, Any]], str]:
    """(профиль, ok) при верном и одобренном коде — код сразу сгорает. Иначе (None, причина):
    bad — неверный/истёк/нет кода; pending — верный, но Командир ещё не одобрил; rejected — отклонён."""
    prof = find_profile(who)
    if prof is None:
        return None, "bad"
    rec = _otp.get(prof["profile"])
    if not rec or rec["expires"] < time.time():
        _otp.pop(prof["profile"], None)
        return None, "bad"
    if rec["status"] == "rejected":
        return None, "rejected"
    rec["attempts"] += 1
    if hmac.compare_digest(rec["hash"], _hash(prof["profile"], (code or "").strip())):
        if rec["status"] == "pending":
            return None, "pending"
        _otp.pop(prof["profile"], None)
        return prof, "ok"
    if rec["attempts"] >= config.OTP_MAX_ATTEMPTS:
        _otp.pop(prof["profile"], None)  # перебор — код сгорает, нужен новый
    return None, "bad"


async def decide(rid: str, approve: bool) -> tuple[bool, str]:
    """Решение Командира по запросу входа: одобрить (код активируется и уходит «своему») или отклонить."""
    entry = next(((p, r) for p, r in _otp.items() if r.get("rid") == rid), None)
    if not entry or entry[1]["expires"] < time.time():
        return False, "Запрос не найден или уже истёк"
    _, rec = entry
    if rec["status"] == "rejected":
        return False, "Уже отклонён"
    if not approve:
        rec["status"] = "rejected"
        rec.pop("code", None)
        if on_reject and rec.get("ip"):
            on_reject(rec["ip"])
        log.info("Вход «%s» отклонён Командиром", rec["who"])
        return True, f"⛔ Вход {rec['who']} отклонён, попытка засчитана в лимит"
    if rec["status"] == "approved":
        return True, "Уже одобрен"
    rec["status"] = "approved"
    if rec.get("own_chat") and rec.get("code"):
        await send(rec["own_chat"], f"DARK · твой вход одобрен. Код: {rec['code']}\n"
                                    "Действует несколько минут, никому его не сообщай.")
        rec.pop("code", None)
        return True, f"✅ Вход {rec['who']} одобрен, код отправлен в его Telegram"
    return True, f"✅ Вход {rec['who']} одобрен — передай ему код из сообщения выше"


# ───────────────────────── обновления бота: кнопки и команды ─────────────────────────

async def handle_update(upd: dict[str, Any]) -> None:
    owner = str(config.OWNER_TELEGRAM_CHAT_ID or "")
    cb = upd.get("callback_query")
    if cb:
        data = str(cb.get("data") or "")
        from_id = str((cb.get("from") or {}).get("id") or "")
        if not owner or from_id != owner or ":" not in data:
            await call("answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": "Нет прав"})
            return
        act, rid = data.split(":", 1)
        ok, text = await decide(rid, act == "ok")
        await call("answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": text[:190]})
        msg = cb.get("message") or {}
        if ok and msg.get("message_id"):
            await call("editMessageText", {"chat_id": owner, "message_id": msg["message_id"],
                                           "text": f"{msg.get('text') or ''}\n\n{text}"[:4000]})
        return
    msg = upd.get("message") or upd.get("edited_message") or {}
    if not msg:
        return
    _remember_chat(msg)
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    text = (msg.get("text") or "").strip()
    if owner and chat_id == owner and text.split(" ")[0].split("@")[0] in ("/approve", "/reject"):
        parts = text.split()
        if len(parts) < 2:
            await send(owner, "Формат: /approve <id> или /reject <id>")
            return
        _, reply = await decide(parts[1], parts[0].startswith("/approve"))
        await send(owner, reply)


def webhook_secret() -> str:
    return hashlib.sha256(f"dark-tg-webhook|{config.TELEGRAM_BOT_TOKEN}".encode()).hexdigest()[:48]


def webhook_url() -> str:
    return f"{config.TELEGRAM_WEBHOOK_BASE}/api/telegram/webhook" if config.TELEGRAM_WEBHOOK_BASE else ""


async def setup_webhook() -> None:
    ok, res = await call("setWebhook", {"url": webhook_url(), "secret_token": webhook_secret(),
                                        "allowed_updates": ["message", "callback_query"]})
    log.info("Telegram webhook %s: %s", "установлен" if ok else "НЕ установлен", webhook_url() if ok else res)


_poller_running = False


async def poll_forever() -> None:
    """Локально: забираем обновления бота сами (getUpdates). Если для бота стоит webhook — Telegram
    ответит 409, тогда опрос выключается (кнопки обработает сервер, на который смотрит webhook)."""
    global _poller_running
    _poller_running = True
    offset = 0
    try:
        while True:
            try:
                async with _client(timeout=40.0) as c:
                    r = await c.post(_url("getUpdates"), json={"offset": offset, "timeout": 25,
                                                               "allowed_updates": ["message", "callback_query"]})
                if r.status_code == 409:
                    log.warning("Telegram: у бота задан webhook — локальный опрос выключен")
                    return
                for upd in (r.json().get("result") or []):
                    offset = max(offset, int(upd.get("update_id", 0)) + 1)
                    try:
                        await handle_update(upd)
                    except Exception:  # noqa: BLE001
                        log.exception("Telegram: ошибка обработки обновления")
            except (httpx.HTTPError, ValueError) as e:
                log.debug("Telegram getUpdates: %s", _safe(e))
                await asyncio.sleep(5)
    finally:
        _poller_running = False
