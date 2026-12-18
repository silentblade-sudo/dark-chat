"""Хранилище в Firebase Realtime Database (REST API) — те же функции и форматы, что у SQLite в db.py.

Включается, когда задан FIREBASE_DB_URL. Узлы базы:
  /chats/{chat_id}                  — чаты (поля как у таблицы sessions + message_count)
  /messages/{chat_id}/m0000000042   — сообщения чата; attachments хранятся JSON-строкой
  /message_index/m0000000042        — chat_id сообщения (поиск/удаление сообщения по одному id)
  /memory/i0000000007               — записи «Долгой памяти»
  /settings/presets/p0000000001     — пресеты (системные промпты)
  /settings/counters/{name}         — счётчики целых id (как AUTOINCREMENT в SQLite)

Ключи с буквенным префиксом и нулями: RTDB не превращает их в массив, а сортировка по ключу
совпадает с порядком id. Доступ: сервисный аккаунт (FIREBASE_SERVICE_ACCOUNT_JSON или
GOOGLE_APPLICATION_CREDENTIALS) — токен уходит заголовком, а не в URL, поэтому не попадает в логи;
без них — запросы без токена (для открытых правил базы).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from . import config
from .prompts import DEFAULT_PRESETS, LEGACY_SLUGS, PREVIOUS_PROMPT_HASHES

log = logging.getLogger("dark_chat.firebase")

DEFAULT_TITLE = "Новый чат"
SESSION_FIELDS = {"id": None, "title": DEFAULT_TITLE, "model": None, "preset_id": None, "chat_summary": "",
                  "summary_upto": 0, "owner_user_id": "owner", "owner_user_name": "",  # старые чаты — Командира
                  "created_at": None, "updated_at": None}
MESSAGE_FIELDS = {"id": None, "session_id": None, "role": None, "content": "", "kind": "chat", "model": None,
                  "attachments": "", "created_at": None}
MEMORY_FIELDS = {"id": None, "category": "fact", "content": "", "priority": 5, "pinned": False,
                 "is_active": True, "source_message_id": None, "scope": "owner_only",  # старые записи — личные
                 "url": "", "link_title": "", "link_note": "", "created_at": None, "updated_at": None}
MEMORY_LINK_FIELDS = ("url", "link_title", "link_note")
ACTIVITY_FIELDS = {"id": None, "timestamp": None, "user_id": None, "user_name": "", "role": "guest",
                   "chat_id": None, "user_message": "", "assistant_reply": "", "is_incident": False,
                   "incident_reason": "", "incident_source": "", "reviewed_by_owner": False}
ACTIVITY_WINDOW = 3000  # из облака читаем не больше стольких последних записей журнала
CODE_FIELDS = {"code": None, "user_id": None, "user_name": "", "role": "guest", "created_at": None}
PERSON_FIELDS = {"user_id": None, "name": "", "status": "trusted", "telegram_chat_id": "", "created_at": None,
                 "updated_at": None}
AUTH_SESSION_FIELDS = {"token_hash": None, "user_id": None, "role": "friend", "user_name": "", "device": "",
                       "created_at": None, "expires_at": None, "last_seen": None}
MEMORY_SCOPES = ("all", "trusted", "owner_only")
PRESET_FIELDS = {"id": None, "slug": None, "name": "", "system_prompt": "", "temperature": 0.7, "top_p": 0.9,
                 "is_default": False, "is_builtin": False, "created_at": None, "updated_at": None}

_SCOPES = ["https://www.googleapis.com/auth/firebase.database",
           "https://www.googleapis.com/auth/userinfo.email"]


class FirebaseError(RuntimeError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _mkey(i: int) -> str:
    return f"m{int(i):010d}"


def _ikey(i: int) -> str:
    return f"i{int(i):010d}"


def _pkey(i: int) -> str:
    return f"p{int(i):010d}"


# ───────────────────────── транспорт ─────────────────────────

class _Client:
    def __init__(self) -> None:
        self.base = config.FIREBASE_DB_URL.rstrip("/")
        self.http = httpx.Client(timeout=httpx.Timeout(config.FIREBASE_TIMEOUT, connect=10))
        self.lock = threading.Lock()
        self.creds: Any = None
        self.auth_mode = "без токена (открытые правила)"
        raw = config.FIREBASE_SERVICE_ACCOUNT_JSON
        try:
            if raw:
                from google.oauth2 import service_account
                info = json.loads(raw, strict=False)  # strict=False: ключ мог вставиться с живыми переводами строк
                self.creds = service_account.Credentials.from_service_account_info(info, scopes=_SCOPES)
                self.auth_mode = "сервисный аккаунт из FIREBASE_SERVICE_ACCOUNT_JSON"
            elif os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
                import google.auth
                self.creds, _ = google.auth.default(scopes=_SCOPES)
                self.auth_mode = "GOOGLE_APPLICATION_CREDENTIALS"
        except ValueError as e:
            # текст исключения не логируем целиком — в нём может оказаться кусок ключа
            raise FirebaseError(f"FIREBASE_SERVICE_ACCOUNT_JSON не читается как JSON-ключ сервисного аккаунта "
                                f"({type(e).__name__})") from None

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        headers = dict(extra or {})
        if self.creds is not None:
            with self.lock:
                if not self.creds.valid:
                    from google.auth.transport.requests import Request
                    try:
                        self.creds.refresh(Request())
                    except Exception as e:  # noqa: BLE001 — текст ошибки Google не логируем: в нём бывают детали ключа
                        raise FirebaseError("Firebase: не удалось получить токен сервисного аккаунта — проверь "
                                            f"FIREBASE_SERVICE_ACCOUNT_JSON ({type(e).__name__})") from None
                headers["Authorization"] = f"Bearer {self.creds.token}"
        return headers

    def request(self, method: str, path: str, *, body: Any = None, params: Optional[dict[str, str]] = None,
                headers: Optional[dict[str, str]] = None, ok_statuses: tuple[int, ...] = ()) -> httpx.Response:
        url = f"{self.base}/{path.strip('/')}.json" if path.strip("/") else f"{self.base}/.json"
        last: Optional[BaseException] = None
        for attempt in range(3):
            try:
                r = self.http.request(method, url, params=params, headers=self._headers(headers),
                                      content=None if body is None else json.dumps(body, ensure_ascii=False))
                if r.status_code in ok_statuses or r.status_code < 300:
                    return r
                if r.status_code in (401, 403):
                    raise FirebaseError("Firebase отказал в доступе (проверь правила базы и ключ сервисного аккаунта).")
                if r.status_code < 500 and r.status_code != 429:
                    detail = ""
                    try:
                        detail = str((r.json() or {}).get("error", ""))[:200]
                    except ValueError:
                        pass
                    raise FirebaseError(f"Firebase: ошибка {r.status_code} {detail}".strip())
                last = FirebaseError(f"Firebase: ошибка {r.status_code}")
            except httpx.TimeoutException as e:
                last = e
            except httpx.TransportError as e:
                last = e
            time.sleep(0.4 * (attempt + 1))
        raise FirebaseError(f"Firebase недоступна: {type(last).__name__}")

    def get(self, path: str, **params: str) -> Any:
        r = self.request("GET", path, params=params or None)
        return r.json()  # null → None

    def put(self, path: str, value: Any) -> None:
        self.request("PUT", path, body=value, params={"print": "silent"})

    def patch(self, path: str, value: dict[str, Any]) -> None:
        if value:
            self.request("PATCH", path, body=value, params={"print": "silent"})

    def delete(self, path: str) -> None:
        self.request("DELETE", path, params={"print": "silent"})

    def next_id(self, name: str, count: int = 1) -> int:
        """Атомарный счётчик через ETag (условная запись): параллельные запросы не получат одинаковый id.
        count > 1 резервирует сразу диапазон: вернётся первый id, следующие — подряд."""
        path = f"settings/counters/{name}"
        for _ in range(20):
            r = self.request("GET", path, headers={"X-Firebase-ETag": "true"})
            cur = int(r.json() or 0)
            etag = r.headers.get("ETag", "")
            w = self.request("PUT", path, body=cur + count, headers={"if-match": etag}, ok_statuses=(412,))
            if w.status_code != 412:
                return cur + 1
        raise FirebaseError("Firebase: не удалось получить новый id (слишком много параллельных записей)")


_client: Optional[_Client] = None


def _fb() -> _Client:
    global _client
    if _client is None:
        _client = _Client()
    return _client


def _dict(value: Any) -> dict[str, Any]:
    """RTDB отдаёт null для пустого узла; на всякий случай принимаем и массив."""
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return {str(i): v for i, v in enumerate(value) if v is not None}
    return {}


def _fill(raw: Any, fields: dict[str, Any]) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    return {k: raw.get(k, default) for k, default in fields.items()}


# ───────────────────────── init ─────────────────────────

def _prompt_hash(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _all_presets() -> list[dict[str, Any]]:
    items = [_fill(v, PRESET_FIELDS) for v in _dict(_fb().get("settings/presets")).values()]
    return sorted([p for p in items if p], key=lambda p: int(p["id"]))


def init_db() -> None:
    fb = _fb()
    log.info("Хранилище: Firebase Realtime Database (%s), доступ: %s", fb.base, fb.auth_mode)
    presets = _all_presets()
    ts = now()
    for p in DEFAULT_PRESETS:
        if any(x["slug"] == p["slug"] for x in presets):
            continue
        name = p["name"]
        if any(x["name"] == name for x in presets):  # имя занято пользовательским пресетом
            name = f"{name} (DARK)"
        if p["is_default"]:
            for x in presets:
                if x["is_default"]:
                    fb.patch(f"settings/presets/{_pkey(x['id'])}", {"is_default": False})
                    x["is_default"] = False
        new = {**PRESET_FIELDS, "id": fb.next_id("presets"), "slug": p["slug"], "name": name,
               "system_prompt": p["system_prompt"], "temperature": p["temperature"], "top_p": p["top_p"],
               "is_default": bool(p["is_default"]), "is_builtin": True, "created_at": ts, "updated_at": ts}
        fb.put(f"settings/presets/{_pkey(new['id'])}", new)
        presets.append(new)
    _migrate_legacy_presets(presets)
    _upgrade_builtin_prompts()
    _ensure_default()


def _migrate_legacy_presets(presets: list[dict[str, Any]]) -> None:
    legacy = [p["id"] for p in presets if p["slug"] in LEGACY_SLUGS]
    if not legacy:
        return
    main_slug = next(p["slug"] for p in DEFAULT_PRESETS if p["is_default"])
    main = next((p for p in presets if p["slug"] == main_slug), None)
    updates: dict[str, Any] = {}
    for sid, chat in _dict(_fb().get("chats")).items():
        if isinstance(chat, dict) and chat.get("preset_id") in legacy:
            updates[f"chats/{sid}/preset_id"] = main["id"] if main else None
    for pid in legacy:
        updates[f"settings/presets/{_pkey(pid)}"] = None
    _fb().patch("", updates)


def _upgrade_builtin_prompts() -> None:
    for p in DEFAULT_PRESETS:
        old = PREVIOUS_PROMPT_HASHES.get(p["slug"], set())
        if not old:
            continue
        row = next((x for x in _all_presets() if x["slug"] == p["slug"]), None)
        if row is None or _prompt_hash(row["system_prompt"]) not in old:
            continue
        _fb().patch(f"settings/presets/{_pkey(row['id'])}", {
            "system_prompt": p["system_prompt"], "temperature": p["temperature"], "top_p": p["top_p"],
            "updated_at": now()})


def _ensure_default() -> None:
    presets = _all_presets()
    if not presets or any(p["is_default"] for p in presets):
        return
    slug = next((p["slug"] for p in DEFAULT_PRESETS if p["is_default"]), None)
    row = next((p for p in presets if slug and p["slug"] == slug), None) or presets[0]
    _fb().patch(f"settings/presets/{_pkey(row['id'])}", {"is_default": True})


# ───────────────────────── presets ─────────────────────────

def list_presets() -> list[dict[str, Any]]:
    return sorted(_all_presets(), key=lambda p: (not p["is_builtin"], int(p["id"])))


def get_preset(preset_id: int) -> Optional[dict[str, Any]]:
    try:
        return _fill(_fb().get(f"settings/presets/{_pkey(int(preset_id))}"), PRESET_FIELDS)
    except (TypeError, ValueError):
        return None


def get_default_preset() -> Optional[dict[str, Any]]:
    presets = _all_presets()
    return next((p for p in presets if p["is_default"]), presets[0] if presets else None)


def _check_name_free(name: str, own_id: Optional[int] = None) -> None:
    if any(p["name"] == name and p["id"] != own_id for p in _all_presets()):
        # тот же тип ошибки, что у SQLite (UNIQUE) — main.py превращает её в понятный ответ
        raise sqlite3.IntegrityError("UNIQUE constraint failed: presets.name")


def create_preset(name: str, system_prompt: str, temperature: float, top_p: float,
                  is_default: bool = False) -> dict[str, Any]:
    name = name.strip()
    _check_name_free(name)
    fb = _fb()
    if is_default:
        fb.patch("", {f"settings/presets/{_pkey(p['id'])}/is_default": False for p in _all_presets()})
    ts = now()
    new = {**PRESET_FIELDS, "id": fb.next_id("presets"), "name": name, "system_prompt": system_prompt,
           "temperature": temperature, "top_p": top_p, "is_default": bool(is_default), "is_builtin": False,
           "created_at": ts, "updated_at": ts}
    fb.put(f"settings/presets/{_pkey(new['id'])}", new)
    _ensure_default()
    return get_preset(new["id"])  # type: ignore[return-value]


def update_preset(preset_id: int, fields: dict[str, Any]) -> Optional[dict[str, Any]]:
    allowed = {"name", "system_prompt", "temperature", "top_p", "is_default"}
    data = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if get_preset(preset_id) is None:
        return None
    fb = _fb()
    if "name" in data:
        data["name"] = str(data["name"]).strip()
        _check_name_free(data["name"], int(preset_id))
    if "is_default" in data:
        data["is_default"] = bool(data["is_default"])
    if data.get("is_default"):
        fb.patch("", {f"settings/presets/{_pkey(p['id'])}/is_default": False for p in _all_presets()})
    if data:
        data["updated_at"] = now()
        fb.patch(f"settings/presets/{_pkey(preset_id)}", data)
    _ensure_default()
    return get_preset(preset_id)


def reset_preset(preset_id: int) -> Optional[dict[str, Any]]:
    preset = get_preset(preset_id)
    if not preset or not preset.get("slug"):
        return None
    base = next((p for p in DEFAULT_PRESETS if p["slug"] == preset["slug"]), None)
    if base is None:
        return None
    return update_preset(preset_id, {"system_prompt": base["system_prompt"], "temperature": base["temperature"],
                                     "top_p": base["top_p"]})


def delete_preset(preset_id: int) -> bool:
    presets = _all_presets()
    if len(presets) <= 1:
        raise ValueError("Нельзя удалить последний пресет")
    if not any(p["id"] == int(preset_id) for p in presets):
        return False
    updates: dict[str, Any] = {f"settings/presets/{_pkey(preset_id)}": None}
    for sid, chat in _dict(_fb().get("chats")).items():  # как ON DELETE SET NULL
        if isinstance(chat, dict) and chat.get("preset_id") == int(preset_id):
            updates[f"chats/{sid}/preset_id"] = None
    _fb().patch("", updates)
    _ensure_default()
    return True


# ───────────────────────── sessions ─────────────────────────

def list_sessions() -> list[dict[str, Any]]:
    out = []
    for raw in _dict(_fb().get("chats")).values():
        item = _fill(raw, SESSION_FIELDS)
        if item:
            item["message_count"] = int(raw.get("message_count") or 0)
            out.append(item)
    out.sort(key=lambda s: (s["updated_at"] or "", s["created_at"] or ""), reverse=True)
    return out


def get_session(session_id: str) -> Optional[dict[str, Any]]:
    if not session_id or "/" in session_id or "." in session_id:
        return None
    return _fill(_fb().get(f"chats/{session_id}"), SESSION_FIELDS)


def create_session(title: Optional[str] = None, model: Optional[str] = None,
                   preset_id: Optional[int] = None, owner_user_id: str = "owner",
                   owner_user_name: str = "") -> dict[str, Any]:
    sid = uuid.uuid4().hex
    ts = now()
    chat = {**SESSION_FIELDS, "id": sid, "title": (title or DEFAULT_TITLE).strip() or DEFAULT_TITLE,
            "model": model, "preset_id": preset_id, "owner_user_id": owner_user_id or "owner",
            "owner_user_name": owner_user_name or "", "created_at": ts, "updated_at": ts, "message_count": 0}
    _fb().put(f"chats/{sid}", chat)
    return get_session(sid)  # type: ignore[return-value]


def update_session(session_id: str, fields: dict[str, Any]) -> Optional[dict[str, Any]]:
    allowed = {"title", "model", "preset_id"}
    data = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "title" in data:
        data["title"] = str(data["title"]).strip()[:200] or DEFAULT_TITLE
    if get_session(session_id) is None:
        return None
    if data:
        data["updated_at"] = now()
        _fb().patch(f"chats/{session_id}", data)
    return get_session(session_id)


def delete_session(session_id: str) -> bool:
    if get_session(session_id) is None:
        return False
    keys = _dict(_fb().get(f"messages/{session_id}", shallow="true")).keys()
    updates: dict[str, Any] = {f"chats/{session_id}": None, f"messages/{session_id}": None}
    updates.update({f"message_index/{k}": None for k in keys})
    _fb().patch("", updates)
    return True


# ───────────────────────── messages ─────────────────────────

def _message(raw: Any) -> Optional[dict[str, Any]]:
    item = _fill(raw, MESSAGE_FIELDS)
    if item is None:
        return None
    att = item.get("attachments")
    try:
        item["attachments"] = json.loads(att) if isinstance(att, str) and att else (att if isinstance(att, list) else [])
    except ValueError:
        item["attachments"] = []
    return item


def _chat_messages(session_id: str, after_id: int = 0) -> list[dict[str, Any]]:
    params = {"orderBy": '"$key"', "startAt": json.dumps(_mkey(after_id + 1))} if after_id else {}
    raw = _dict(_fb().get(f"messages/{session_id}", **params))
    items = [m for m in (_message(v) for v in raw.values()) if m]
    return sorted(items, key=lambda m: int(m["id"]))


def add_message(session_id: str, role: str, content: str, kind: str = "chat",
                model: Optional[str] = None, attachments: Optional[list[dict[str, Any]]] = None) -> int:
    fb = _fb()
    mid = fb.next_id("messages")
    ts = now()
    msg = {"id": mid, "session_id": session_id, "role": role, "content": content, "kind": kind, "model": model,
           "attachments": json.dumps(attachments, ensure_ascii=False) if attachments else "", "created_at": ts}
    count = int(_fb().get(f"chats/{session_id}/message_count") or 0)
    fb.patch("", {f"messages/{session_id}/{_mkey(mid)}": msg, f"message_index/{_mkey(mid)}": session_id,
                  f"chats/{session_id}/updated_at": ts, f"chats/{session_id}/message_count": count + 1})
    return mid


def get_messages(session_id: str) -> list[dict[str, Any]]:
    return _chat_messages(session_id)


def get_recent_messages(session_id: str, limit: int) -> list[dict[str, Any]]:
    items = [m for m in _chat_messages(session_id) if m["role"] in ("user", "assistant")]
    return items[-limit:] if limit > 0 else []


def get_messages_after(session_id: str, after_id: int) -> list[dict[str, Any]]:
    return [m for m in _chat_messages(session_id, int(after_id or 0))
            if m["role"] in ("user", "assistant") and int(m["id"]) > int(after_id or 0)]


def get_first_user_message(session_id: str) -> Optional[dict[str, Any]]:
    return next((m for m in _chat_messages(session_id) if m["role"] == "user"), None)


def set_session_summary(session_id: str, summary: str, upto: int) -> None:
    if get_session(session_id) is not None:
        _fb().patch(f"chats/{session_id}", {"chat_summary": summary, "summary_upto": int(upto)})


def get_message(message_id: int) -> Optional[dict[str, Any]]:
    sid = _fb().get(f"message_index/{_mkey(message_id)}")
    if not isinstance(sid, str):
        return None
    return _message(_fb().get(f"messages/{sid}/{_mkey(message_id)}"))


def delete_message(message_id: int) -> bool:
    msg = get_message(message_id)
    if msg is None:
        return False
    sid = msg["session_id"]
    chat = get_session(sid) or {}
    count = int(_fb().get(f"chats/{sid}/message_count") or 1)
    updates: dict[str, Any] = {f"messages/{sid}/{_mkey(message_id)}": None,
                               f"message_index/{_mkey(message_id)}": None,
                               f"chats/{sid}/message_count": max(0, count - 1)}
    if chat and int(message_id) <= int(chat.get("summary_upto") or 0):
        # удалили сообщение, которое уже пересказано в сводке, — сводку пересоберём с нуля
        updates[f"chats/{sid}/chat_summary"] = ""
        updates[f"chats/{sid}/summary_upto"] = 0
    _fb().patch("", updates)
    return True


def import_chat(chat: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Восстанавливает чат из экспорта под новым id; существующие чаты не трогает."""
    fb = _fb()
    sid = uuid.uuid4().hex
    ts = now()
    id_map: dict[int, int] = {}
    updates: dict[str, Any] = {}
    for m in messages:
        mid = fb.next_id("messages")
        old = m.get("id")
        if isinstance(old, int):
            id_map[old] = mid
        updates[f"messages/{sid}/{_mkey(mid)}"] = {
            "id": mid, "session_id": sid, "role": m["role"], "content": m.get("content") or "",
            "kind": m.get("kind") or "chat", "model": m.get("model"),
            "attachments": json.dumps(m["attachments"], ensure_ascii=False) if m.get("attachments") else "",
            "created_at": m.get("created_at") or ts}
        updates[f"message_index/{_mkey(mid)}"] = sid
    upto_old = int(chat.get("summary_upto") or 0)
    upto = max((new for old, new in id_map.items() if old <= upto_old), default=0) if upto_old else 0
    updates[f"chats/{sid}"] = {
        **SESSION_FIELDS, "id": sid, "title": (str(chat.get("title") or DEFAULT_TITLE).strip()[:200] or DEFAULT_TITLE),
        "model": chat.get("model"), "preset_id": chat.get("preset_id"),
        "owner_user_id": chat.get("owner_user_id") or "owner", "owner_user_name": chat.get("owner_user_name") or "",
        "chat_summary": (chat.get("chat_summary") or "") if upto else "", "summary_upto": upto,
        "created_at": chat.get("created_at") or ts, "updated_at": chat.get("updated_at") or ts,
        "message_count": len(messages)}
    fb.patch("", updates)
    return get_session(sid)  # type: ignore[return-value]


# ───────────────────────── memory ─────────────────────────

def _all_memory() -> list[dict[str, Any]]:
    return [m for m in (_fill(v, MEMORY_FIELDS) for v in _dict(_fb().get("memory")).values()) if m]


def list_memory(q: Optional[str] = None, category: Optional[str] = None,
                active_only: bool = False) -> list[dict[str, Any]]:
    items = _all_memory()
    if q:
        ql = q.lower()  # как LIKE в SQLite: без учёта регистра
        items = [m for m in items if ql in (m["content"] or "").lower()]
    if category:
        items = [m for m in items if m["category"] == category]
    if active_only:
        items = [m for m in items if m["is_active"]]
    items.sort(key=lambda m: m["updated_at"] or "", reverse=True)
    items.sort(key=lambda m: (bool(m["pinned"]), int(m["priority"] or 0)), reverse=True)
    return items


def get_memory(item_id: int) -> Optional[dict[str, Any]]:
    try:
        return _fill(_fb().get(f"memory/{_ikey(int(item_id))}"), MEMORY_FIELDS)
    except (TypeError, ValueError):
        return None


def create_memory(category: str, content: str, priority: int = 5, pinned: bool = False,
                  is_active: bool = True, source_message_id: Optional[int] = None,
                  scope: str = "owner_only", url: str = "", link_title: str = "",
                  link_note: str = "") -> dict[str, Any]:
    fb = _fb()
    ts = now()
    item = {"id": fb.next_id("memory"), "category": category, "content": content.strip(), "priority": priority,
            "pinned": bool(pinned), "is_active": bool(is_active), "source_message_id": source_message_id,
            "scope": scope if scope in MEMORY_SCOPES else "owner_only", "url": (url or "").strip(),
            "link_title": (link_title or "").strip(), "link_note": (link_note or "").strip(),
            "created_at": ts, "updated_at": ts}
    fb.put(f"memory/{_ikey(item['id'])}", item)
    return get_memory(item["id"])  # type: ignore[return-value]


def update_memory(item_id: int, fields: dict[str, Any]) -> Optional[dict[str, Any]]:
    allowed = {"category", "content", "priority", "pinned", "is_active", "scope", *MEMORY_LINK_FIELDS}
    data = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if data.get("scope") not in (None, *MEMORY_SCOPES):
        data.pop("scope")
    for k in MEMORY_LINK_FIELDS:
        if k in data:
            data[k] = str(data[k]).strip()
    for k in ("pinned", "is_active"):
        if k in data:
            data[k] = bool(data[k])
    if "content" in data:
        data["content"] = str(data["content"]).strip()
    if get_memory(item_id) is None:
        return None
    if data:
        data["updated_at"] = now()
        _fb().patch(f"memory/{_ikey(item_id)}", data)
    return get_memory(item_id)


def delete_memory(item_id: int) -> bool:
    if get_memory(item_id) is None:
        return False
    _fb().delete(f"memory/{_ikey(item_id)}")
    return True


# ───────────────────────── коды доступа (/access_codes/{code}) ─────────────────────────

def list_access_codes() -> list[dict[str, Any]]:
    items = [_fill(v, CODE_FIELDS) for v in _dict(_fb().get("access_codes")).values()]
    return sorted([c for c in items if c], key=lambda c: (c["created_at"] or "", c["code"] or ""))


def get_access_code(code: str) -> Optional[dict[str, Any]]:
    if not code or any(ch in code for ch in "./#$[]"):
        return None
    return _fill(_fb().get(f"access_codes/{code}"), CODE_FIELDS)


def create_access_code(code: str, user_id: str, user_name: str, role: str) -> dict[str, Any]:
    fb = _fb()
    # условная запись (if-match по ETag пустого узла): два одинаковых кода не создадутся
    r = fb.request("GET", f"access_codes/{code}", headers={"X-Firebase-ETag": "true"})
    if r.json() is not None:
        raise sqlite3.IntegrityError("UNIQUE constraint failed: access_codes.code")
    item = {"code": code, "user_id": user_id, "user_name": user_name, "role": role, "created_at": now()}
    w = fb.request("PUT", f"access_codes/{code}", body=item, headers={"if-match": r.headers.get("ETag", "")},
                   ok_statuses=(412,))
    if w.status_code == 412:
        raise sqlite3.IntegrityError("UNIQUE constraint failed: access_codes.code")
    return item


def delete_access_code(code: str) -> bool:
    if get_access_code(code) is None:
        return False
    _fb().delete(f"access_codes/{code}")
    return True


def create_memories(items: list[dict[str, Any]]) -> int:
    """Пакетная запись памяти (импорт JSON): один диапазон id и одна многопутевая запись."""
    if not items:
        return 0
    fb = _fb()
    first = fb.next_id("memory", len(items))
    ts = now()
    patch = {}
    for n, it in enumerate(items):
        iid = first + n
        patch[_ikey(iid)] = {
            "id": iid, "category": it["category"], "content": it["content"].strip(),
            "priority": int(it.get("priority", 5)), "pinned": bool(it.get("pinned")), "is_active": True,
            "source_message_id": None, "scope": it.get("scope") if it.get("scope") in MEMORY_SCOPES else "owner_only",
            **{k: str(it.get(k) or "").strip() for k in MEMORY_LINK_FIELDS},
            "created_at": ts, "updated_at": ts}
    fb.patch("memory", patch)
    return len(items)


# ───────────────────────── журнал активности (/activity_logs/a{id}) ─────────────────────────

def _akey(i: int) -> str:
    return f"a{int(i):010d}"


# Журнал читается тяжёлым запросом (limitToLast=3000). Список и сводка админки приходят парой — один снимок на
# несколько секунд вместо повторного чтения; запись и «прочитано» сбрасывают его.
ACTIVITY_CACHE_SECONDS = 5.0
_activity_cache: dict[str, Any] = {"at": 0.0, "items": None}


def _drop_activity_cache() -> None:
    _activity_cache.update(at=0.0, items=None)


def _recent_activity() -> list[dict[str, Any]]:
    if _activity_cache["items"] is not None and time.monotonic() - _activity_cache["at"] < ACTIVITY_CACHE_SECONDS:
        return [dict(i) for i in _activity_cache["items"]]
    raw = _dict(_fb().get("activity_logs", orderBy='"$key"', limitToLast=str(ACTIVITY_WINDOW)))
    items = [_fill(v, ACTIVITY_FIELDS) for v in raw.values()]
    items = sorted([i for i in items if i and i["id"] is not None], key=lambda i: int(i["id"]), reverse=True)
    _activity_cache.update(at=time.monotonic(), items=items)
    return [dict(i) for i in items]


def add_activity(entry: dict[str, Any]) -> dict[str, Any]:
    fb = _fb()
    item = {**ACTIVITY_FIELDS, **{k: v for k, v in entry.items() if k in ACTIVITY_FIELDS},
            "id": fb.next_id("activity"), "timestamp": entry.get("timestamp") or now(),
            "is_incident": bool(entry.get("is_incident")), "reviewed_by_owner": False}
    fb.put(f"activity_logs/{_akey(item['id'])}", item)
    _drop_activity_cache()
    return item


def list_activity(incidents_only: bool = False, user_id: Optional[str] = None, unreviewed_only: bool = False,
                  since: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
    out = []
    for i in _recent_activity():
        if (incidents_only and not i["is_incident"]) or (user_id and i["user_id"] != user_id) \
                or (unreviewed_only and i["reviewed_by_owner"]) or (since and (i["timestamp"] or "") < since):
            continue
        out.append(i)
        if len(out) >= max(1, int(limit)):
            break
    return out


def mark_activity_reviewed(ids: Optional[list[int]] = None, incidents_only: bool = False) -> int:
    wanted = None if ids is None else {int(i) for i in ids}
    patch = {}
    for i in _recent_activity():
        if i["reviewed_by_owner"] or (incidents_only and not i["is_incident"]):
            continue
        if wanted is None or int(i["id"]) in wanted:
            patch[f"{_akey(i['id'])}/reviewed_by_owner"] = True
    if patch:
        _fb().patch("activity_logs", patch)  # одна многопутевая запись
        _drop_activity_cache()
    return len(patch)


# функции, которыми db.py подменяет SQLite-версии при заданном FIREBASE_DB_URL
# ───────────── «свои» (/people/{user_id}) и входы устройств (/auth_sessions/{token_hash}) ─────────────

def _safe_key(key: str) -> bool:
    return bool(key) and not any(ch in key for ch in "./#$[]")


def list_people() -> list[dict[str, Any]]:
    items = [_fill(v, PERSON_FIELDS) for v in _dict(_fb().get("people")).values()]
    return sorted([p for p in items if p], key=lambda p: (p["created_at"] or "", p["name"] or ""))


def get_person(user_id: str) -> Optional[dict[str, Any]]:
    return _fill(_fb().get(f"people/{user_id}"), PERSON_FIELDS) if _safe_key(user_id) else None


def save_person(user_id: str, name: str, status: str = "trusted", telegram_chat_id: str = "") -> dict[str, Any]:
    old = get_person(user_id)
    ts = now()
    item = {"user_id": user_id, "name": name, "status": status, "telegram_chat_id": telegram_chat_id,
            "created_at": (old or {}).get("created_at") or ts, "updated_at": ts}
    _fb().put(f"people/{user_id}", item)
    return item


def delete_person(user_id: str) -> bool:
    if get_person(user_id) is None:
        return False
    delete_auth_sessions_of(user_id)
    _fb().delete(f"people/{user_id}")
    return True


def create_auth_session(token_hash: str, user_id: str, role: str, user_name: str, device: str,
                        expires_at: str) -> dict[str, Any]:
    ts = now()
    item = {"token_hash": token_hash, "user_id": user_id, "role": role, "user_name": user_name,
            "device": device[:120], "created_at": ts, "expires_at": expires_at, "last_seen": ts}
    _fb().put(f"auth_sessions/{token_hash}", item)
    return item


def get_auth_session(token_hash: str) -> Optional[dict[str, Any]]:
    return _fill(_fb().get(f"auth_sessions/{token_hash}"), AUTH_SESSION_FIELDS) if _safe_key(token_hash) else None


def touch_auth_session(token_hash: str) -> None:
    if _safe_key(token_hash):
        _fb().patch(f"auth_sessions/{token_hash}", {"last_seen": now()})


def list_auth_sessions() -> list[dict[str, Any]]:
    items = [_fill(v, AUTH_SESSION_FIELDS) for v in _dict(_fb().get("auth_sessions")).values()]
    return sorted([s for s in items if s], key=lambda s: s["last_seen"] or "", reverse=True)


def delete_auth_session(token_hash: str) -> bool:
    if get_auth_session(token_hash) is None:
        return False
    _fb().delete(f"auth_sessions/{token_hash}")
    return True


def delete_auth_sessions_of(user_id: str) -> int:
    mine = [s for s in list_auth_sessions() if s["user_id"] == user_id]
    if mine:
        _fb().patch("auth_sessions", {s["token_hash"]: None for s in mine})
    return len(mine)


PUBLIC = [
    "init_db", "list_presets", "get_preset", "get_default_preset", "create_preset", "update_preset",
    "reset_preset", "delete_preset", "list_sessions", "get_session", "create_session", "update_session",
    "delete_session", "add_message", "get_messages", "get_recent_messages", "get_messages_after",
    "get_first_user_message", "set_session_summary", "get_message", "delete_message", "import_chat",
    "list_memory", "get_memory", "create_memory", "update_memory", "delete_memory",
    "list_access_codes", "get_access_code", "create_access_code", "delete_access_code",
    "add_activity", "list_activity", "mark_activity_reviewed", "create_memories",
    "list_people", "get_person", "save_person", "delete_person",
    "create_auth_session", "get_auth_session", "touch_auth_session", "list_auth_sessions",
    "delete_auth_session", "delete_auth_sessions_of",
]
