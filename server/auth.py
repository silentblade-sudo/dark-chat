"""Кто сейчас пишет DARK и что ему можно видеть.

Роль — как человек вошёл: owner (ТОЛЬКО вход Командира кодом из Telegram, либо локальный режим без ACCESS_CODE),
friend (именной код или
вход «своего» через Telegram), guest (общий гостевой код + имя, которое ничего не подтверждает).
Уровень доступа (tier) — что ему открыто; считается на сервере при каждом запросе:
  owner   — Командир, всё;
  trusted — подтверждённый «свой»: профиль в people со статусом trusted и без пометки «Предатель» в досье;
  others  — все остальные: гости, «свои» со снятым статусом, «Предатели».
Клиент присылает X-Session-Token (вход устройства) или X-Access-Code (+ X-User-Name для гостя).
ACCESS_CODE включает закрытый режим, но сам по себе прав Командира НЕ даёт: в форме входа он отклоняется.
Сессия устройства хранит role и user_id в базе — заголовки и текст чата их не меняют.
AccessCodeGuard (server/main.py) кладёт пользователя в CURRENT_USER — его читают эндпоинты и сборка промпта.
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
TIERS = ("owner", "trusted", "others")
TIER_LABELS = {"owner": "Командир", "trusted": "Свой", "others": "Гость"}
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без похожих O/0, I/1


def owner_user() -> dict[str, Any]:
    return {"role": "owner", "user_id": "owner", "user_name": config.OWNER_NAME, "tier": "owner", "traitor": False}


ANONYMOUS = {"role": "guest", "user_id": "anonymous", "user_name": "", "tier": "others", "traitor": False}
# по умолчанию — никто: права Командира даёт только AccessCodeGuard (вход по Telegram или локальный режим без кода)
CURRENT_USER: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("dark_user", default=ANONYMOUS)


def current_user() -> dict[str, Any]:
    return CURRENT_USER.get()


def is_owner(user: Optional[dict[str, Any]] = None) -> bool:
    return (user or current_user()).get("role") == "owner"


def tier(user: Optional[dict[str, Any]] = None) -> str:
    """owner / trusted / others — что открыто собеседнику (см. docstring модуля)."""
    user = user or current_user()
    if user.get("role") == "owner":
        return "owner"
    return user.get("tier") if user.get("tier") in TIERS else "others"


def is_trusted(user: Optional[dict[str, Any]] = None) -> bool:
    return tier(user) in ("owner", "trusted")


def clean_name(raw: str) -> str:
    """Имя для интерфейса и промпта: одна строка, без служебных символов, до 40 знаков."""
    name = re.sub(r"[\x00-\x1f<>\[\]{}`#*_|\\]", " ", unquote(raw or ""))
    return " ".join(name.split())[:40].strip()


def session_token_of(scope_headers: list[tuple[bytes, bytes]]) -> Optional[str]:
    for k, v in scope_headers:
        if k == b"x-session-token":
            token = v.decode("latin-1", errors="replace").strip()
            return token if re.fullmatch(r"[A-Za-z0-9_-]{20,128}", token) else None
    return None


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
    _people_cache.clear()
    _traitors_cache.clear()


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


# ───────────── «свои» и «Предатели»: статус считается на сервере, а не берётся из промпта ─────────────

_people_cache: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}
_traitors_cache: dict[str, tuple[float, set[str]]] = {}
_PEOPLE_TTL = 20.0

_DOSSIER_NAME = re.compile(r"^\s*Досье:\s*(.+?)\s*$", re.MULTILINE)
# статус — отдельной строкой «Статус: Предатель…» (так пишет импорт досье) или явный флаг isTraitor: true
_TRAITOR_MARK = re.compile(r"^\s*(статус|status)\s*:\s*(предатель|traitor)\b|\bisTraitor\W{0,4}true\b", re.I | re.M)


def person(user_id: str) -> Optional[dict[str, Any]]:
    hit = _people_cache.get(user_id)
    if hit and time.monotonic() - hit[0] < _PEOPLE_TTL:
        return hit[1]
    rec = db.get_person(user_id)
    _people_cache[user_id] = (time.monotonic(), rec)
    return rec


def traitor_names() -> set[str]:
    """Имена из досье со статусом «Предатель» (casefold). Кэш — 20 секунд."""
    hit = _traitors_cache.get("all")
    if hit and time.monotonic() - hit[0] < _PEOPLE_TTL:
        return hit[1]
    names: set[str] = set()
    for item in db.list_memory(category="dossier"):
        m = _DOSSIER_NAME.search(item["content"])
        if m and _TRAITOR_MARK.search(item["content"]):
            names.add(m.group(1).split("·")[0].strip().casefold())
    _traitors_cache["all"] = (time.monotonic(), names)
    return names


def _is_traitor(name: str) -> bool:
    return bool(name) and name.strip().casefold() in traitor_names()


def _with_tier(user: dict[str, Any]) -> dict[str, Any]:
    """Уровень доступа по данным сервера: профиль «своего» и досье. Снятый статус и «Предатель» — others."""
    if user["role"] == "owner":
        return {**user, "tier": "owner", "traitor": False}
    traitor = _is_traitor(user.get("user_name") or "")
    trusted = False
    if user["role"] == "friend":
        rec = person(user["user_id"])
        trusted = bool(rec and rec.get("status") == "trusted")
    return {**user, "tier": "trusted" if trusted and not traitor else "others", "traitor": traitor}


def ensure_person_for_friend(user_id: str, name: str) -> None:
    """Старые именные коды выдавал сам Командир — их владельцы считаются подтверждёнными «своими»."""
    if db.get_person(user_id) is None:
        db.save_person(user_id, name or "Свой", "trusted")
        _people_cache.pop(user_id, None)


def seed_trusted_names() -> None:
    """Профили «своих» из TRUSTED_NAMES: создаются один раз, статус потом меняет только Командир."""
    existing = {p["name"].casefold() for p in db.list_people()}
    for code in db.list_access_codes():  # у кого уже есть именной код — профиль заводим на его user_id
        if code["role"] == "friend" and db.get_person(code["user_id"]) is None:
            db.save_person(code["user_id"], code["user_name"] or "Свой", "trusted")
            existing.add((code["user_name"] or "").casefold())
    for name in config.TRUSTED_NAMES:
        if name.casefold() not in existing:
            db.save_person(new_user_id(), clean_name(name), "trusted")
            existing.add(name.casefold())


# ───────────────────────── входы устройств ─────────────────────────

def token_hash(token: str) -> str:
    return hashlib.sha256(("dark-session|" + token).encode()).hexdigest()


def new_session(user: dict[str, Any], device: str) -> str:
    """Токен входа устройства: в базе только его хэш. Срок — SESSION_DAYS."""
    token = secrets.token_urlsafe(32)
    expires = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + config.SESSION_DAYS * 86400))
    db.create_auth_session(token_hash(token), user["user_id"], user["role"], user.get("user_name") or "",
                           device, expires)
    return token


_touched: dict[str, float] = {}


def _from_session(token: str) -> Optional[dict[str, Any]]:
    th = token_hash(token)
    hit = _cache.get("s:" + th)
    rec = hit[1] if hit and time.monotonic() - hit[0] < _CACHE_TTL else None
    if rec is None:
        rec = db.get_auth_session(th)
        _cache["s:" + th] = (time.monotonic(), rec)
    if not rec or (rec.get("expires_at") or "") < time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()):
        return None
    if time.monotonic() - _touched.get(th, 0) > 600:  # «последний вход» — не чаще раза в 10 минут
        _touched[th] = time.monotonic()
        try:
            db.touch_auth_session(th)
        except Exception:  # noqa: BLE001 — отметка времени не должна ронять запрос
            pass
    if rec["role"] == "owner":
        return owner_user()
    p = person(rec["user_id"])
    if not p:  # профиль удалён — вход больше не действует
        return None
    return {"role": "friend", "user_id": rec["user_id"], "user_name": p["name"] or rec["user_name"]}


def resolve(code: Optional[str], name: str, session: Optional[str] = None) -> tuple[Optional[dict[str, Any]], str]:
    """(пользователь с tier, статус). Статус: ok | no_code | bad_code | need_name | bad_session."""
    if not config.ACCESS_CODE:
        return owner_user(), "ok"  # локальный режим без кода — как раньше, один хозяин
    if session:
        user = _from_session(session)
        if user:
            return _with_tier(user), "ok"
        if not code:
            return None, "bad_session"
    if not code:
        return None, "no_code"
    if _same(code, config.ACCESS_CODE):
        # Командир входит только одноразовым кодом из Telegram — статический код прав не даёт
        return None, "bad_code"
    rec = _lookup(code)
    if rec is None:
        return None, "bad_code"
    if rec["role"] == "friend":
        ensure_person_for_friend(rec["user_id"], rec["user_name"])
        return _with_tier({"role": "friend", "user_id": rec["user_id"], "user_name": rec["user_name"] or "Свой"}), "ok"
    if not name:
        return None, "need_name"
    # даже «Silent Blade» или «Лиора» с гостевым кодом остаётся гостем: имя прав не даёт
    return _with_tier({"role": "guest", "user_id": guest_id(code, name), "user_name": name}), "ok"


NEW_CODE_LEN = 16  # 16 символов из 32 — 80 бит: перебором не подобрать


def new_code(prefix: str = "") -> str:
    """Криптостойкий код доступа: secrets, буквы и цифры, тело — 16 символов (+ необязательный префикс)."""
    body = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(NEW_CODE_LEN))
    prefix = re.sub(r"[^A-Za-z0-9]", "", prefix)[:8].upper()
    return f"{prefix}-{body}" if prefix else body


def new_user_id() -> str:
    return "u-" + secrets.token_hex(5)


# ───────────────────────── защита от перебора ─────────────────────────

def client_ip(headers: list[tuple[bytes, bytes]], client: Any) -> str:
    """IP для ограничения попыток. Заголовок берётся только если ему можно верить (CLIENT_IP_HEADER):
    на Render перед сервисом стоит Cloudflare, он сам ставит True-Client-IP / CF-Connecting-IP.
    Левую часть X-Forwarded-For не используем никогда: её присылает клиент — подменой можно было бы
    обойти блокировку. Без доверенного заголовка — адрес TCP-соединения."""
    names = [n.encode() for n in config.CLIENT_IP_HEADERS]
    if names:
        found = {k: v for k, v in headers if k in names}
        for n in names:
            if n in found:
                val = found[n].decode("latin-1", errors="replace").split(",")[-1].strip()
                if val:
                    return val[:64]
    return str((client or ("?",))[0])


class Limiter:
    """AUTH_MAX_FAILS неверных кодов (доступ, OTP, отозванная сессия, неизвестный профиль) с одного IP —
    блокировка на AUTH_LOCK_SECONDS. Один общий счётчик для всех способов входа."""

    def __init__(self) -> None:
        self.fails: dict[str, list[float]] = {}
        self.until: dict[str, float] = {}

    def blocked(self, key: str) -> bool:
        until = self.until.get(key, 0.0)
        if until and until <= time.monotonic():
            self.until.pop(key, None)
            self.fails.pop(key, None)
            return False
        return bool(until)

    def fail(self, key: str) -> bool:
        """Учесть неудачу. True — ключ только что заблокирован."""
        now = time.monotonic()
        recent = [t for t in self.fails.get(key, []) if now - t < config.AUTH_LOCK_SECONDS] + [now]
        self.fails[key] = recent
        if len(self.fails) > 10_000:  # не копим память от сканеров
            for k in list(self.fails)[:5_000]:
                self.fails.pop(k, None)
        if len(recent) >= config.AUTH_MAX_FAILS:
            self.until[key] = now + config.AUTH_LOCK_SECONDS
            return True
        return False

    def reset(self) -> None:
        self.fails.clear()
        self.until.clear()


LIMITER = Limiter()
