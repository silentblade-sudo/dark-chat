"""Слой хранения: SQLite с автосозданием таблиц и базовых пресетов."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from . import config
from .prompts import DEFAULT_PRESETS, LEGACY_SLUGS, PREVIOUS_PROMPT_HASHES

log = logging.getLogger("dark_chat.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS presets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    slug          TEXT UNIQUE,
    name          TEXT NOT NULL UNIQUE,
    system_prompt TEXT NOT NULL,
    temperature   REAL NOT NULL DEFAULT 0.7,
    top_p         REAL NOT NULL DEFAULT 0.9,
    is_default    INTEGER NOT NULL DEFAULT 0,
    is_builtin    INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL DEFAULT 'Новый чат',
    model      TEXT,
    preset_id  INTEGER REFERENCES presets(id) ON DELETE SET NULL,
    chat_summary TEXT NOT NULL DEFAULT '',
    summary_upto INTEGER NOT NULL DEFAULT 0,
    owner_user_id   TEXT NOT NULL DEFAULT 'owner',
    owner_user_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role       TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content    TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'chat',
    model      TEXT,
    attachments TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

CREATE TABLE IF NOT EXISTS memory_items (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    category          TEXT NOT NULL DEFAULT 'fact',
    content           TEXT NOT NULL,
    priority          INTEGER NOT NULL DEFAULT 5,
    pinned            INTEGER NOT NULL DEFAULT 0,
    is_active         INTEGER NOT NULL DEFAULT 1,
    source_message_id INTEGER,
    scope             TEXT NOT NULL DEFAULT 'owner_only',
    url               TEXT NOT NULL DEFAULT '',
    link_title        TEXT NOT NULL DEFAULT '',
    link_note         TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_active ON memory_items(is_active, pinned, priority);

CREATE TABLE IF NOT EXISTS activity_logs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp         TEXT NOT NULL,
    user_id           TEXT NOT NULL,
    user_name         TEXT NOT NULL DEFAULT '',
    role              TEXT NOT NULL,
    chat_id           TEXT,
    user_message      TEXT NOT NULL DEFAULT '',
    assistant_reply   TEXT NOT NULL DEFAULT '',
    is_incident       INTEGER NOT NULL DEFAULT 0,
    incident_reason   TEXT NOT NULL DEFAULT '',
    incident_source   TEXT NOT NULL DEFAULT '',
    reviewed_by_owner INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_activity_time ON activity_logs(timestamp);
CREATE INDEX IF NOT EXISTS idx_activity_review ON activity_logs(reviewed_by_owner, is_incident);

CREATE TABLE IF NOT EXISTS access_codes (
    code       TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    user_name  TEXT NOT NULL DEFAULT '',
    role       TEXT NOT NULL CHECK (role IN ('friend', 'guest')),
    created_at TEXT NOT NULL
);

-- «Свои»: профили, которые подтвердил Командир (status trusted) или с которых статус снят (revoked)
CREATE TABLE IF NOT EXISTS people (
    user_id          TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'trusted' CHECK (status IN ('trusted', 'revoked')),
    telegram_chat_id TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

-- Входы устройств (после кода из Telegram): храним только хэш токена
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('owner', 'friend')),
    user_name  TEXT NOT NULL DEFAULT '',
    device     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);
"""

DEFAULT_TITLE = "Новый чат"
# Видимость записи памяти: all — общие сведения (видят все, кроме досье), trusted — «свои» и Командир,
# owner_only — «Секретно», только Командир
MEMORY_SCOPES = ("all", "trusted", "owner_only")
MEMORY_LINK_FIELDS = ("url", "link_title", "link_note")


def _link(fields: dict[str, Any]) -> tuple[str, str, str]:
    return tuple(str(fields.get(k) or "").strip() for k in MEMORY_LINK_FIELDS)  # type: ignore[return-value]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _row(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    item = dict(row)
    if "attachments" in item:  # у сообщений: JSON-список прикреплённых файлов
        try:
            item["attachments"] = json.loads(item["attachments"]) if item["attachments"] else []
        except ValueError:
            item["attachments"] = []
    return item


def _rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [_row(r) for r in rows]


def _bools(item: Optional[dict[str, Any]], *keys: str) -> Optional[dict[str, Any]]:
    if item is None:
        return None
    for k in keys:
        if k in item:
            item[k] = bool(item[k])
    return item


# ───────────────────────── init ─────────────────────────

def _writable_dir(path: Path) -> Optional[str]:
    """Создаёт каталог и проверяет запись. None — всё в порядке, иначе текст ошибки."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".write-test-{uuid.uuid4().hex[:8]}"
        probe.write_bytes(b"ok")
        probe.unlink()
        return None
    except OSError as e:
        return f"{type(e).__name__}: {e}"


def _prepare_db_path() -> None:
    """Проверяет DB_PATH до первого подключения. Если каталог недоступен для записи (диск не подключён,
    нет прав, опечатка в пути) — громко пишет в лог и переносит базу во временный каталог, чтобы сервис
    поднялся. Данные там НЕ переживут перезапуск — это аварийный режим, а не норма."""
    target = config.DB_PATH
    err = _writable_dir(target.parent)
    if err is None:
        return
    fallback = Path(tempfile.gettempdir()) / "dark-chat" / target.name
    log.error("SQLite: каталог %s недоступен (%s). Проверь DB_PATH и подключение диска. "
              "Временно использую %s — чаты и память пропадут при перезапуске. "
              "Для постоянного хранения на Render: FIREBASE_DB_URL или постоянный диск с DB_PATH.",
              target.parent, err, fallback)
    fb_err = _writable_dir(fallback.parent)
    if fb_err is not None:
        raise RuntimeError(f"SQLite: нет доступного для записи каталога ни в DB_PATH ({target.parent}: {err}), "
                           f"ни во временном ({fallback.parent}: {fb_err})")
    config.DB_PATH = fallback
    global DB_FALLBACK
    DB_FALLBACK = f"{target} недоступен ({err}); временная база: {fallback}"


DB_FALLBACK = ""  # непусто — база работает во временном каталоге (видно в /api/health)


def init_db() -> None:
    _prepare_db_path()
    with get_conn() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        _migrate_session_summary(conn)
        _migrate_message_attachments(conn)
        _migrate_multiuser(conn)
        ts = now()
        for p in DEFAULT_PRESETS:
            exists = conn.execute("SELECT 1 FROM presets WHERE slug = ?", (p["slug"],)).fetchone()
            if exists:
                continue
            name = p["name"]
            # если пользователь занял имя своим пресетом — не падаем
            if conn.execute("SELECT 1 FROM presets WHERE name = ?", (name,)).fetchone():
                name = f"{name} (DARK)"
            if p["is_default"]:
                # новый встроенный пресет по умолчанию становится основным (однократно, при создании)
                conn.execute("UPDATE presets SET is_default = 0")
            conn.execute(
                """INSERT INTO presets (slug, name, system_prompt, temperature, top_p,
                                        is_default, is_builtin, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                (p["slug"], name, p["system_prompt"], p["temperature"], p["top_p"],
                 int(p["is_default"]), ts, ts),
            )
        _migrate_legacy_presets(conn)
        _upgrade_builtin_prompts(conn)
        _ensure_default(conn)


def _migrate_session_summary(conn: sqlite3.Connection) -> None:
    """Добавляет в старую таблицу sessions поля накопительной сводки (чаты не трогает).
    chat_summary — сжатый пересказ старых сообщений, summary_upto — id последнего
    сообщения, которое уже вошло в сводку (0 — сводки нет)."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if "chat_summary" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN chat_summary TEXT NOT NULL DEFAULT ''")
    if "summary_upto" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN summary_upto INTEGER NOT NULL DEFAULT 0")


def _migrate_message_attachments(conn: sqlite3.Connection) -> None:
    """Добавляет к старой таблице messages поле для прикреплённых файлов."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
    if "attachments" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN attachments TEXT NOT NULL DEFAULT ''")


def _migrate_multiuser(conn: sqlite3.Connection) -> None:
    """Владелец чата и видимость памяти. Старые чаты — Командира (owner), старые записи памяти —
    личные (owner_only): ничего приватного не утечёт к гостям, пока Командир сам не откроет запись."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if "owner_user_id" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT 'owner'")
    if "owner_user_name" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN owner_user_name TEXT NOT NULL DEFAULT ''")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(memory_items)").fetchall()}
    if "scope" not in cols:
        conn.execute("ALTER TABLE memory_items ADD COLUMN scope TEXT NOT NULL DEFAULT 'owner_only'")
    for col in MEMORY_LINK_FIELDS:  # записи-ссылки: адрес, заголовок, заметка
        if col not in cols:
            conn.execute(f"ALTER TABLE memory_items ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")


def _prompt_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _upgrade_builtin_prompts(conn: sqlite3.Connection) -> None:
    """Обновляет промпт встроенного пресета до текущей версии, если в базе лежит
    одна из прошлых встроенных версий (т.е. пользователь его не редактировал)."""
    for p in DEFAULT_PRESETS:
        old_hashes = PREVIOUS_PROMPT_HASHES.get(p["slug"], set())
        if not old_hashes:
            continue
        row = conn.execute("SELECT id, system_prompt FROM presets WHERE slug = ?", (p["slug"],)).fetchone()
        if row is None or _prompt_hash(row["system_prompt"]) not in old_hashes:
            continue
        conn.execute(
            "UPDATE presets SET system_prompt = ?, temperature = ?, top_p = ?, updated_at = ? WHERE id = ?",
            (p["system_prompt"], p["temperature"], p["top_p"], now(), row["id"]),
        )


def _migrate_legacy_presets(conn: sqlite3.Connection) -> None:
    """Удаляет встроенные пресеты прошлых версий; их чаты переводит на основной пресет."""
    placeholders = ", ".join("?" for _ in LEGACY_SLUGS)
    legacy = [r["id"] for r in conn.execute(
        f"SELECT id FROM presets WHERE slug IN ({placeholders})", LEGACY_SLUGS).fetchall()]
    if not legacy:
        return
    main_slug = next(p["slug"] for p in DEFAULT_PRESETS if p["is_default"])
    main = conn.execute("SELECT id FROM presets WHERE slug = ?", (main_slug,)).fetchone()
    ids = ", ".join("?" for _ in legacy)
    if main is not None:
        conn.execute(f"UPDATE sessions SET preset_id = ? WHERE preset_id IN ({ids})", (main["id"], *legacy))
    conn.execute(f"DELETE FROM presets WHERE id IN ({ids})", legacy)


def _ensure_default(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM presets WHERE is_default = 1").fetchone():
        return
    slug = next((p["slug"] for p in DEFAULT_PRESETS if p["is_default"]), None)
    row = None
    if slug:
        row = conn.execute("SELECT id FROM presets WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        row = conn.execute("SELECT id FROM presets ORDER BY id LIMIT 1").fetchone()
    if row is not None:
        conn.execute("UPDATE presets SET is_default = 1 WHERE id = ?", (row["id"],))


# ───────────────────────── presets ─────────────────────────

def _preset(item: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    return _bools(item, "is_default", "is_builtin")


def list_presets() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM presets ORDER BY is_builtin DESC, id").fetchall()
    return [_preset(r) for r in _rows(rows)]


def get_preset(preset_id: int) -> Optional[dict[str, Any]]:
    with get_conn() as conn:
        return _preset(_row(conn.execute("SELECT * FROM presets WHERE id = ?", (preset_id,)).fetchone()))


def get_default_preset() -> Optional[dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM presets WHERE is_default = 1 LIMIT 1").fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM presets ORDER BY id LIMIT 1").fetchone()
        return _preset(_row(row))


def create_preset(name: str, system_prompt: str, temperature: float, top_p: float,
                  is_default: bool = False) -> dict[str, Any]:
    ts = now()
    with get_conn() as conn:
        if is_default:
            conn.execute("UPDATE presets SET is_default = 0")
        cur = conn.execute(
            """INSERT INTO presets (name, system_prompt, temperature, top_p, is_default,
                                    is_builtin, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 0, ?, ?)""",
            (name.strip(), system_prompt, temperature, top_p, int(is_default), ts, ts),
        )
        _ensure_default(conn)
        new_id = cur.lastrowid
    return get_preset(new_id)  # type: ignore[return-value]


def update_preset(preset_id: int, fields: dict[str, Any]) -> Optional[dict[str, Any]]:
    allowed = {"name", "system_prompt", "temperature", "top_p", "is_default"}
    data = {k: v for k, v in fields.items() if k in allowed and v is not None}
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM presets WHERE id = ?", (preset_id,)).fetchone():
            return None
        if data.get("is_default"):
            conn.execute("UPDATE presets SET is_default = 0")
        if "is_default" in data:
            data["is_default"] = int(bool(data["is_default"]))
        if "name" in data:
            data["name"] = str(data["name"]).strip()
        if data:
            data["updated_at"] = now()
            sets = ", ".join(f"{k} = ?" for k in data)
            conn.execute(f"UPDATE presets SET {sets} WHERE id = ?", (*data.values(), preset_id))
        _ensure_default(conn)
    return get_preset(preset_id)


def reset_preset(preset_id: int) -> Optional[dict[str, Any]]:
    preset = get_preset(preset_id)
    if not preset or not preset.get("slug"):
        return None
    base = next((p for p in DEFAULT_PRESETS if p["slug"] == preset["slug"]), None)
    if base is None:
        return None
    return update_preset(preset_id, {
        "system_prompt": base["system_prompt"],
        "temperature": base["temperature"],
        "top_p": base["top_p"],
    })


def delete_preset(preset_id: int) -> bool:
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM presets").fetchone()["c"]
        if total <= 1:
            raise ValueError("Нельзя удалить последний пресет")
        cur = conn.execute("DELETE FROM presets WHERE id = ?", (preset_id,))
        _ensure_default(conn)
        return cur.rowcount > 0


# ───────────────────────── sessions ─────────────────────────

def list_sessions() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS message_count
               FROM sessions s ORDER BY s.updated_at DESC, s.created_at DESC"""
        ).fetchall()
    return _rows(rows)


def get_session(session_id: str) -> Optional[dict[str, Any]]:
    with get_conn() as conn:
        return _row(conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone())


def create_session(title: Optional[str] = None, model: Optional[str] = None,
                   preset_id: Optional[int] = None, owner_user_id: str = "owner",
                   owner_user_name: str = "") -> dict[str, Any]:
    sid = uuid.uuid4().hex
    ts = now()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO sessions (id, title, model, preset_id, owner_user_id, owner_user_name, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (sid, (title or DEFAULT_TITLE).strip() or DEFAULT_TITLE, model, preset_id,
             owner_user_id or "owner", owner_user_name or "", ts, ts),
        )
    return get_session(sid)  # type: ignore[return-value]


def update_session(session_id: str, fields: dict[str, Any]) -> Optional[dict[str, Any]]:
    allowed = {"title", "model", "preset_id"}
    data = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "title" in data:
        data["title"] = str(data["title"]).strip()[:200] or DEFAULT_TITLE
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone():
            return None
        if data:
            data["updated_at"] = now()
            sets = ", ".join(f"{k} = ?" for k in data)
            conn.execute(f"UPDATE sessions SET {sets} WHERE id = ?", (*data.values(), session_id))
    return get_session(session_id)


def delete_session(session_id: str) -> bool:
    with get_conn() as conn:
        return conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,)).rowcount > 0


# ───────────────────────── messages ─────────────────────────

def add_message(session_id: str, role: str, content: str, kind: str = "chat",
                model: Optional[str] = None, attachments: Optional[list[dict[str, Any]]] = None) -> int:
    ts = now()
    att = json.dumps(attachments, ensure_ascii=False) if attachments else ""
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO messages (session_id, role, content, kind, model, attachments, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (session_id, role, content, kind, model, att, ts),
        )
        conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (ts, session_id))
        return int(cur.lastrowid)


def get_messages(session_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE session_id = ? ORDER BY id", (session_id,)
        ).fetchall()
    return _rows(rows)


def get_recent_messages(session_id: str, limit: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM messages WHERE session_id = ? AND role IN ('user', 'assistant')
               ORDER BY id DESC LIMIT ?""",
            (session_id, limit),
        ).fetchall()
    return list(reversed(_rows(rows)))


def get_messages_after(session_id: str, after_id: int) -> list[dict[str, Any]]:
    """Все реплики чата (user/assistant) с id > after_id — то, что ещё не вошло в сводку."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM messages WHERE session_id = ? AND role IN ('user', 'assistant') AND id > ?
               ORDER BY id""",
            (session_id, after_id),
        ).fetchall()
    return _rows(rows)


def get_first_user_message(session_id: str) -> Optional[dict[str, Any]]:
    with get_conn() as conn:
        return _row(conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND role = 'user' ORDER BY id LIMIT 1",
            (session_id,),
        ).fetchone())


def set_session_summary(session_id: str, summary: str, upto: int) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE sessions SET chat_summary = ?, summary_upto = ? WHERE id = ?",
                     (summary, upto, session_id))


def get_message(message_id: int) -> Optional[dict[str, Any]]:
    with get_conn() as conn:
        return _row(conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())


def delete_message(message_id: int) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT m.session_id, s.summary_upto FROM messages m JOIN sessions s ON s.id = m.session_id
               WHERE m.id = ?""", (message_id,)).fetchone()
        deleted = conn.execute("DELETE FROM messages WHERE id = ?", (message_id,)).rowcount > 0
        if deleted and row is not None and message_id <= row["summary_upto"]:
            # удалили сообщение, которое уже пересказано в сводке, — сводку пересоберём с нуля
            conn.execute("UPDATE sessions SET chat_summary = '', summary_upto = 0 WHERE id = ?",
                         (row["session_id"],))
        return deleted


# ───────────────────────── memory ─────────────────────────

def _memory(item: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    return _bools(item, "pinned", "is_active")


def list_memory(q: Optional[str] = None, category: Optional[str] = None,
                active_only: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM memory_items WHERE 1 = 1"
    params: list[Any] = []
    if q:
        sql += " AND content LIKE ?"
        params.append(f"%{q}%")
    if category:
        sql += " AND category = ?"
        params.append(category)
    if active_only:
        sql += " AND is_active = 1"
    sql += " ORDER BY pinned DESC, priority DESC, updated_at DESC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_memory(r) for r in _rows(rows)]


def get_memory(item_id: int) -> Optional[dict[str, Any]]:
    with get_conn() as conn:
        return _memory(_row(conn.execute("SELECT * FROM memory_items WHERE id = ?", (item_id,)).fetchone()))


def create_memory(category: str, content: str, priority: int = 5, pinned: bool = False,
                  is_active: bool = True, source_message_id: Optional[int] = None,
                  scope: str = "owner_only", url: str = "", link_title: str = "",
                  link_note: str = "") -> dict[str, Any]:
    ts = now()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO memory_items (category, content, priority, pinned, is_active,
                                         source_message_id, scope, url, link_title, link_note, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (category, content.strip(), priority, int(pinned), int(is_active), source_message_id,
             scope if scope in MEMORY_SCOPES else "owner_only",
             *_link({"url": url, "link_title": link_title, "link_note": link_note}), ts, ts),
        )
        new_id = cur.lastrowid
    return get_memory(new_id)  # type: ignore[return-value]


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
            data[k] = int(bool(data[k]))
    if "content" in data:
        data["content"] = str(data["content"]).strip()
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM memory_items WHERE id = ?", (item_id,)).fetchone():
            return None
        if data:
            data["updated_at"] = now()
            sets = ", ".join(f"{k} = ?" for k in data)
            conn.execute(f"UPDATE memory_items SET {sets} WHERE id = ?", (*data.values(), item_id))
    return get_memory(item_id)


def delete_memory(item_id: int) -> bool:
    with get_conn() as conn:
        return conn.execute("DELETE FROM memory_items WHERE id = ?", (item_id,)).rowcount > 0


# ───────────────────────── импорт чата из экспорта ─────────────────────────

def import_chat(chat: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Восстанавливает чат из экспорта под новым id (существующие чаты не трогает).
    Время сообщений сохраняется; сводка начала чата переносится с пересчётом id."""
    sid = uuid.uuid4().hex
    ts = now()
    id_map: dict[int, int] = {}
    with get_conn() as conn:
        preset_id = chat.get("preset_id")
        if preset_id is not None and not conn.execute("SELECT 1 FROM presets WHERE id = ?", (preset_id,)).fetchone():
            preset_id = None
        conn.execute(
            """INSERT INTO sessions (id, title, model, preset_id, owner_user_id, owner_user_name, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (sid, str(chat.get("title") or DEFAULT_TITLE).strip()[:200] or DEFAULT_TITLE, chat.get("model"),
             preset_id, chat.get("owner_user_id") or "owner", chat.get("owner_user_name") or "",
             chat.get("created_at") or ts, chat.get("updated_at") or ts),
        )
        for m in messages:
            att = m.get("attachments")
            cur = conn.execute(
                """INSERT INTO messages (session_id, role, content, kind, model, attachments, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (sid, m["role"], m.get("content") or "", m.get("kind") or "chat", m.get("model"),
                 json.dumps(att, ensure_ascii=False) if att else "", m.get("created_at") or ts),
            )
            if isinstance(m.get("id"), int):
                id_map[m["id"]] = int(cur.lastrowid)
        upto_old = int(chat.get("summary_upto") or 0)
        upto = max((new for old, new in id_map.items() if old <= upto_old), default=0) if upto_old else 0
        if upto:
            conn.execute("UPDATE sessions SET chat_summary = ?, summary_upto = ? WHERE id = ?",
                         (chat.get("chat_summary") or "", upto, sid))
    return get_session(sid)  # type: ignore[return-value]


# ───────────────────────── коды доступа друзей и гостей ─────────────────────────

def list_access_codes() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _rows(conn.execute("SELECT * FROM access_codes ORDER BY created_at, code").fetchall())


def get_access_code(code: str) -> Optional[dict[str, Any]]:
    with get_conn() as conn:
        return _row(conn.execute("SELECT * FROM access_codes WHERE code = ?", (code,)).fetchone())


def create_access_code(code: str, user_id: str, user_name: str, role: str) -> dict[str, Any]:
    """Бросает sqlite3.IntegrityError, если такой код уже есть."""
    with get_conn() as conn:
        conn.execute("INSERT INTO access_codes (code, user_id, user_name, role, created_at) VALUES (?, ?, ?, ?, ?)",
                     (code, user_id, user_name, role, now()))
    return get_access_code(code)  # type: ignore[return-value]


def delete_access_code(code: str) -> bool:
    with get_conn() as conn:
        return conn.execute("DELETE FROM access_codes WHERE code = ?", (code,)).rowcount > 0


def create_memories(items: list[dict[str, Any]]) -> int:
    """Пакетная запись памяти (импорт JSON) одной транзакцией."""
    ts = now()
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO memory_items (category, content, priority, pinned, is_active, scope, url, link_title,
                                         link_note, created_at, updated_at)
               VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)""",
            [(it["category"], it["content"].strip(), int(it.get("priority", 5)), int(bool(it.get("pinned"))),
              it.get("scope") if it.get("scope") in MEMORY_SCOPES else "owner_only", *_link(it), ts, ts)
             for it in items],
        )
    return len(items)


# ───────────────────────── журнал активности друзей и гостей ─────────────────────────

def _activity(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    item = _row(row)
    if item is not None:
        item["is_incident"] = bool(item["is_incident"])
        item["reviewed_by_owner"] = bool(item["reviewed_by_owner"])
    return item


def add_activity(entry: dict[str, Any]) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO activity_logs (timestamp, user_id, user_name, role, chat_id, user_message,
                   assistant_reply, is_incident, incident_reason, incident_source, reviewed_by_owner)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
            (entry.get("timestamp") or now(), entry["user_id"], entry.get("user_name") or "", entry["role"],
             entry.get("chat_id"), entry.get("user_message") or "", entry.get("assistant_reply") or "",
             int(bool(entry.get("is_incident"))), entry.get("incident_reason") or "",
             entry.get("incident_source") or ""),
        )
        return _activity(conn.execute("SELECT * FROM activity_logs WHERE id = ?", (cur.lastrowid,)).fetchone())  # type: ignore[return-value]


def list_activity(incidents_only: bool = False, user_id: Optional[str] = None, unreviewed_only: bool = False,
                  since: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
    """Свежие записи первыми."""
    sql, args = "SELECT * FROM activity_logs WHERE 1=1", []
    if incidents_only:
        sql += " AND is_incident = 1"
    if user_id:
        sql += " AND user_id = ?"
        args.append(user_id)
    if unreviewed_only:
        sql += " AND reviewed_by_owner = 0"
    if since:
        sql += " AND timestamp >= ?"
        args.append(since)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    with get_conn() as conn:
        return [_activity(r) for r in conn.execute(sql, args).fetchall()]  # type: ignore[misc]


def mark_activity_reviewed(ids: Optional[list[int]] = None, incidents_only: bool = False) -> int:
    """ids=None — отметить все непрочитанные (или только инциденты). Возвращает число отмеченных."""
    sql, args = "UPDATE activity_logs SET reviewed_by_owner = 1 WHERE reviewed_by_owner = 0", []
    if ids is not None:
        if not ids:
            return 0
        sql += f" AND id IN ({','.join('?' * len(ids))})"
        args += [int(i) for i in ids]
    if incidents_only:
        sql += " AND is_incident = 1"
    with get_conn() as conn:
        return conn.execute(sql, args).rowcount




# ───────────────────────── «свои» (профили) и входы устройств ─────────────────────────

def list_people() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _rows(conn.execute("SELECT * FROM people ORDER BY created_at, name").fetchall())


def get_person(user_id: str) -> Optional[dict[str, Any]]:
    with get_conn() as conn:
        return _row(conn.execute("SELECT * FROM people WHERE user_id = ?", (user_id,)).fetchone())


def save_person(user_id: str, name: str, status: str = "trusted", telegram_chat_id: str = "") -> dict[str, Any]:
    ts = now()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO people (user_id, name, status, telegram_chat_id, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, status = excluded.status,
                   telegram_chat_id = excluded.telegram_chat_id, updated_at = excluded.updated_at""",
            (user_id, name, status, telegram_chat_id, ts, ts))
    return get_person(user_id)  # type: ignore[return-value]


def delete_person(user_id: str) -> bool:
    with get_conn() as conn:
        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
        return conn.execute("DELETE FROM people WHERE user_id = ?", (user_id,)).rowcount > 0


def create_auth_session(token_hash: str, user_id: str, role: str, user_name: str, device: str,
                        expires_at: str) -> dict[str, Any]:
    ts = now()
    with get_conn() as conn:
        conn.execute("""INSERT INTO auth_sessions (token_hash, user_id, role, user_name, device, created_at,
                                                   expires_at, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                     (token_hash, user_id, role, user_name, device[:120], ts, expires_at, ts))
    return get_auth_session(token_hash)  # type: ignore[return-value]


def get_auth_session(token_hash: str) -> Optional[dict[str, Any]]:
    with get_conn() as conn:
        return _row(conn.execute("SELECT * FROM auth_sessions WHERE token_hash = ?", (token_hash,)).fetchone())


def touch_auth_session(token_hash: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE auth_sessions SET last_seen = ? WHERE token_hash = ?", (now(), token_hash))


def list_auth_sessions() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _rows(conn.execute("SELECT * FROM auth_sessions ORDER BY last_seen DESC").fetchall())


def delete_auth_session(token_hash: str) -> bool:
    with get_conn() as conn:
        return conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,)).rowcount > 0


def delete_auth_sessions_of(user_id: str) -> int:
    with get_conn() as conn:
        return conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,)).rowcount


# ───────────────────────── выбор хранилища ─────────────────────────
# Блок ОБЯЗАТЕЛЬНО последний в файле: всё, что определено ниже него, перекрыло бы версии для Firebase.
# FIREBASE_DB_URL задан → функции из firebase_db.PUBLIC подменяют SQLite-версии (те же сигнатуры и форматы).
# Не задан → локальный SQLite (DB_PATH).
STORAGE = "sqlite"
if config.FIREBASE_DB_URL:
    from . import firebase_db as _firebase

    for _name in _firebase.PUBLIC:
        globals()[_name] = getattr(_firebase, _name)
    _leaks = [n for n in _firebase.PUBLIC if getattr(globals()[n], "__module__", "") != _firebase.__name__]
    if _leaks:  # защита от повторения: функция хранилища в режиме Firebase не должна ходить в SQLite
        raise RuntimeError(f"db.py: в режиме Firebase остались SQLite-функции: {', '.join(_leaks)}")
    STORAGE = "firebase"
