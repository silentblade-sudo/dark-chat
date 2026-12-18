"""DARK чат — FastAPI-сервер: API + раздача веб-клиента."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
import mimetypes
import re
import time
from datetime import datetime
from collections import OrderedDict
import sqlite3
from contextlib import asynccontextmanager
from typing import Annotated, Literal, Any, AsyncIterator, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BaseModel, Field

from . import activity, attachments as att_mod, auth, config, db, llm, telegram
from .attachments import Attachment, AttachmentError
from .memory import (CATEGORY_LABELS, LINK_FIELDS, clean_url, filter_items, format_memory_block, link_content,
                     sections as memory_sections, select_memory, sort_items, visible as memory_visible)
from .speech import clean_for_speech
from .prompts import (TRUSTED_STYLE, ANALYSIS_INSTRUCTIONS, CASUAL_INSTRUCTIONS, CHAT_SUMMARY_HEADER, CLASSIFY_SYSTEM,
                      COMPACT_SYSTEM, CONFLICT_INSTRUCTIONS, CORE_RULES, GEMINI_RULES, STYLE_REMINDER, SUMMARIZE_SYSTEM,
                      build_analysis_message, capabilities_block, interlocutor_block, looks_like_conversation,
                      mentions_any, name_pattern)

log = logging.getLogger("dark_chat")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        db.init_db()
    except Exception:
        log.exception("Хранилище не запустилось (%s). SQLite: проверь DB_PATH и права на каталог; "
                      "Firebase: FIREBASE_DB_URL и FIREBASE_SERVICE_ACCOUNT_JSON.",
                      "Firebase" if db.STORAGE == "firebase" else f"SQLite {config.DB_PATH}")
        raise
    if config.ACCESS_CODE:
        try:
            auth.seed_trusted_names()  # профили «своих» из TRUSTED_NAMES и старых именных кодов
        except Exception:  # не критично для запуска: профили можно добавить в «Доступ и коды»
            log.exception("Не удалось создать профили «своих» из TRUSTED_NAMES — сервис продолжает работу")
    if config.ACCESS_CODE and not (telegram.enabled() and config.OWNER_TELEGRAM_CHAT_ID):
        log.warning("ACCESS_CODE задан, но вход Командира через Telegram не настроен (TELEGRAM_BOT_TOKEN, "
                    "OWNER_TELEGRAM_CHAT_ID). Права Командира выдаются ТОЛЬКО по коду из Telegram — "
                    "пока это не настроено, войти Командиром нельзя.")
    telegram.on_reject = auth.LIMITER.fail  # отклонённый Командиром вход — в общий лимит попыток IP
    poller = None
    if telegram.enabled() and config.ACCESS_CODE:
        if telegram.webhook_url():
            await telegram.setup_webhook()
        elif config.TELEGRAM_POLLING:
            poller = asyncio.create_task(telegram.poll_forever())
    log.info("Хранилище: %s", "Firebase" if db.STORAGE == "firebase" else f"SQLite {config.DB_PATH}"
             + (" (АВАРИЙНО, временный каталог)" if db.DB_FALLBACK else ""))
    log.info("БД: %s | Ollama: %s | модель по умолчанию: %s | Gemini: %s | код доступа: %s",
             config.DB_PATH, "выключена (CLOUD_MODE)" if config.CLOUD_MODE else config.OLLAMA_URL,
             llm.default_model(), ", ".join(f"{m['name']} ({m['provider']})" for m in llm.cloud_models()) or "выключено",
             "включён" if config.ACCESS_CODE else "нет")
    yield
    if poller:
        poller.cancel()


app = FastAPI(title="DARK чат", version="1.0.0", lifespan=lifespan)

LOCKED = "Слишком много неверных попыток. Вход с этого адреса временно заблокирован — попробуй через 10 минут."


class AccessCodeGuard:
    """Определяет, кто пишет: Командир (вход по коду из Telegram), «свой» (именной код или Telegram) или гость
    (гостевой код + имя). Без ACCESS_CODE вход свободный и каждый запрос — от Командира (локальный режим).
    Все /api/... (кроме входа) требуют кода или токена устройства. Подбор: auth.LIMITER — после
    AUTH_MAX_FAILS неверных попыток с одного IP блокировка на AUTH_LOCK_SECONDS (429)."""

    PUBLIC = {"/api/auth/status", "/api/auth/otp/request", "/api/auth/otp/verify", "/api/telegram/webhook"}

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("method") == "OPTIONS" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        if not config.ACCESS_CODE or scope["path"] in self.PUBLIC:
            token = auth.CURRENT_USER.set(auth.owner_user() if not config.ACCESS_CODE else auth.ANONYMOUS)
            try:
                return await self.app(scope, receive, send)
            finally:
                auth.CURRENT_USER.reset(token)
        ip = auth.client_ip(scope.get("headers") or [], scope.get("client"))
        if auth.LIMITER.blocked(ip):
            return await JSONResponse({"detail": LOCKED}, status_code=429)(scope, receive, send)
        code, name = auth.headers_of(scope.get("headers") or [])
        session = auth.session_token_of(scope.get("headers") or [])
        user, status = auth.resolve(code, name, session)
        if user is None:
            if status in ("bad_code", "bad_session"):
                auth.LIMITER.fail(ip)  # 5-я неудача ещё 401, со следующего запроса — 429
            body = ({"detail": "Назови себя, чтобы войти по гостевому коду", "auth_required": True,
                     "require_name": True} if status == "need_name"
                    else {"detail": "Вход устройства истёк или отозван — войди заново", "auth_required": True,
                          "session_expired": True} if status == "bad_session"
                    else {"detail": "Нужен код доступа", "auth_required": True})
            return await JSONResponse(body, status_code=401)(scope, receive, send)
        token = auth.CURRENT_USER.set(user)  # видно эндпоинтам и сборке промпта (в т.ч. внутри SSE-стрима)
        try:
            return await self.app(scope, receive, send)
        finally:
            auth.CURRENT_USER.reset(token)


app.add_middleware(AccessCodeGuard)

_allow_all = "*" in config.CORS_ORIGINS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if _allow_all else config.CORS_ORIGINS,
    allow_credentials=not _allow_all,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ───────────────────────── схемы ─────────────────────────

class SessionCreate(BaseModel):
    title: Optional[str] = None
    model: Optional[str] = None
    preset_id: Optional[int] = None


class SessionUpdate(BaseModel):
    title: Optional[str] = None
    model: Optional[str] = None
    preset_id: Optional[int] = None


class PresetIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    system_prompt: str = Field(min_length=1, max_length=50_000)
    temperature: float = Field(0.7, ge=0.0, le=2.0)
    top_p: float = Field(0.9, ge=0.0, le=1.0)
    is_default: bool = False


class PresetUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    system_prompt: Optional[str] = Field(None, min_length=1, max_length=50_000)
    temperature: Optional[float] = Field(None, ge=0.0, le=2.0)
    top_p: Optional[float] = Field(None, ge=0.0, le=1.0)
    is_default: Optional[bool] = None


def _memory_text(v: Any) -> Any:
    """Содержание записи памяти: без пробелов по краям, не пустое, не длиннее MEMORY_MAX_CHARS."""
    if v is None or not isinstance(v, str):
        return v
    v = v.replace("\x00", "").strip()
    if not v:
        raise ValueError("Пустая запись")
    if len(v) > config.MEMORY_MAX_CHARS:
        raise ValueError(f"Запись длиннее {config.MEMORY_MAX_CHARS:,} символов ({len(v):,})".replace(",", " "))
    return v


MemoryText = Annotated[str, AfterValidator(_memory_text)]


LinkText = Annotated[Optional[str], Field(None, max_length=2048)]


class MemoryIn(BaseModel):
    category: str = "fact"
    content: Optional[MemoryText] = None  # у ссылки можно не задавать: сервер соберёт из адреса и заметки
    url: LinkText = None
    link_title: Optional[str] = Field(None, max_length=300)
    link_note: Optional[str] = Field(None, max_length=5000)
    priority: int = Field(5, ge=1, le=10)
    pinned: bool = False
    is_active: bool = True
    source_message_id: Optional[int] = None
    # all — общие сведения (видят все, кроме досье); trusted — «свои»; owner_only — «Секретно», только Командир
    scope: Literal["all", "trusted", "owner_only"] = "owner_only"


class MemoryUpdate(BaseModel):
    category: Optional[str] = None
    content: Optional[MemoryText] = None
    priority: Optional[int] = Field(None, ge=1, le=10)
    pinned: Optional[bool] = None
    is_active: Optional[bool] = None
    scope: Optional[Literal["all", "trusted", "owner_only"]] = None
    url: LinkText = None
    link_title: Optional[str] = Field(None, max_length=300)
    link_note: Optional[str] = Field(None, max_length=5000)


class AccessCodeIn(BaseModel):
    user_name: str = Field("", max_length=40)
    role: Literal["friend", "guest"] = "guest"
    code: Optional[str] = Field(None, max_length=64)  # пусто — сгенерировать


class ChatRequest(BaseModel):
    session_id: Optional[str] = None
    message: str = Field("", max_length=5_000_000)
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)
    model: Optional[str] = None
    preset_id: Optional[int] = None
    use_memory: bool = True
    temperature: Optional[float] = Field(None, ge=0.0, le=2.0)
    top_p: Optional[float] = Field(None, ge=0.0, le=1.0)
    # «только выбранная модель»: без перехода на запасные (ошибка — сразу, с кнопкой «Повторить»)
    strict_model: bool = False


class AnalyzeRequest(BaseModel):
    session_id: Optional[str] = None
    conversation: str = Field(min_length=1, max_length=5_000_000)
    goal: str = Field("", max_length=100_000)
    context: str = Field("", max_length=200_000)
    model: Optional[str] = None
    preset_id: Optional[int] = None
    use_memory: bool = True
    new_session: bool = False
    strict_model: bool = False


def _check_category(category: Optional[str]) -> None:
    if category is not None and category not in CATEGORY_LABELS:
        raise HTTPException(422, f"Неизвестная категория. Допустимо: {', '.join(CATEGORY_LABELS)}")


# ───────────────────────── служебное ─────────────────────────

@app.get("/api/auth/status")
async def auth_status(request: Request) -> dict[str, Any]:
    """Публичный: нужен ли код, подходит ли переданный и кто под ним входит."""
    if not config.ACCESS_CODE:
        user = auth.owner_user()
        return {"required": False, "ok": True, "authenticated": True, "require_name": False, **user,
                "role_label": auth.ROLE_LABELS["owner"], "tier_label": auth.TIER_LABELS["owner"],
                "telegram_login": False}
    code, name = auth.headers_of(request.scope.get("headers") or [])
    session = auth.session_token_of(request.scope.get("headers") or [])
    user, status = auth.resolve(code, name, session)
    if _guard_blocked(request):
        raise HTTPException(429, LOCKED)
    if status in ("bad_code", "bad_session"):
        _guard_instance_fail(request)
    if user is None:
        return {"required": True, "ok": False, "authenticated": False, "require_name": status == "need_name",
                "session_expired": status == "bad_session", "role": None, "user_id": None, "user_name": None,
                "telegram_login": telegram.enabled(),
                "trusted_login": bool(telegram.enabled() and config.TRUSTED_CODEWORD and config.OWNER_TELEGRAM_CHAT_ID)}
    return {"required": True, "ok": True, "authenticated": True, "require_name": False, **user,
            "role_label": auth.ROLE_LABELS[user["role"]], "tier_label": auth.TIER_LABELS[auth.tier(user)],
            "via_session": bool(session and auth.session_token_of(request.scope.get("headers") or [])
                                and not code), "telegram_login": telegram.enabled(),
                "trusted_login": bool(telegram.enabled() and config.TRUSTED_CODEWORD and config.OWNER_TELEGRAM_CHAT_ID)}


# ───────────────────────── вход с другого устройства: код из Telegram ─────────────────────────

class OtpRequestIn(BaseModel):
    who: str = Field(min_length=1, max_length=40)
    codeword: Optional[str] = Field(None, max_length=100)  # общее кодовое слово «своих»; Командиру не нужно
    device: str = Field("", max_length=300)


class OtpVerifyIn(BaseModel):
    who: str = Field(min_length=1, max_length=40)
    code: str = Field(min_length=4, max_length=12)
    device: str = Field("", max_length=200)


OTP_SENT = "Если профиль привязан к Telegram, код уже отправлен. Он действует несколько минут."
OTP_ASKED = ("Запрос отправлен Командиру. Код придёт после его одобрения — в твой Telegram, если он привязан, "
             "или от самого Командира. Код действует несколько минут.")


@app.post("/api/auth/otp/request")
async def otp_request(body: OtpRequestIn, request: Request) -> dict[str, Any]:
    """Публичный: отправить одноразовый код в привязанный Telegram. Ответ одинаковый для любого имени —
    по нему нельзя узнать, есть ли такой профиль."""
    if not config.ACCESS_CODE or not telegram.enabled():
        raise HTTPException(400, "Вход через Telegram не настроен на сервере")
    if _guard_blocked(request):
        raise HTTPException(429, LOCKED)
    who = auth.clean_name(body.who)
    ctx = {"ip": _guard_key(request), "ua": (body.device or request.headers.get("user-agent") or "")[:300]}
    owner = telegram.is_owner_alias(who)
    ok, why = await telegram.request_code(who, body.codeword, ctx)
    if not ok:
        log.info("Код входа не отправлен (%s)", why)
        if why == "bad_codeword":  # кодовое слово — общий секрет «своих»: каждая ошибка — в лимит
            _guard_instance_fail(request)
            raise HTTPException(401, "Кодовое слово неверное — вход отклонён")
        if why == "unknown":
            _guard_instance_fail(request)  # перебор имён тормозим так же, как перебор кодов
    return {"ok": True, "message": OTP_SENT if owner else OTP_ASKED, "needs_approval":
            not owner and config.TRUSTED_LOGIN_APPROVAL}


@app.post("/api/auth/otp/verify")
async def otp_verify(body: OtpVerifyIn, request: Request) -> dict[str, Any]:
    """Публичный: проверить код и выдать токен входа этого устройства (X-Session-Token)."""
    if not config.ACCESS_CODE or not telegram.enabled():
        raise HTTPException(400, "Вход через Telegram не настроен на сервере")
    if _guard_blocked(request):
        raise HTTPException(429, LOCKED)
    prof, why = telegram.verify_code(auth.clean_name(body.who), body.code)
    if why == "pending":  # код верный, но Командир ещё не нажал «Одобрить»
        raise HTTPException(403, "Командир ещё не одобрил вход. Подожди и введи код снова.")
    if prof is None:
        _guard_instance_fail(request)
        if why == "rejected":
            raise HTTPException(403, "Вход отклонён Командиром")
        raise HTTPException(401, "Код неверный или истёк — запроси новый")
    user = auth.owner_user() if prof["role"] == "owner" else {
        "role": "friend", "user_id": prof["user_id"], "user_name": prof["user_name"]}
    device = (body.device or request.headers.get("user-agent") or "")[:200]
    token = auth.new_session(user, device)
    who_text = config.OWNER_NAME if prof["role"] == "owner" else prof["user_name"]
    # о каждом входе — Командиру: кто, роль, устройство, IP, время
    await telegram.send(config.OWNER_TELEGRAM_CHAT_ID, telegram.report(
        f"✅ DARK · вход выполнен: {who_text} ({auth.ROLE_LABELS[prof['role']]})", who_text,
        {"ip": _guard_key(request), "ua": device}, "не требуется" if prof["role"] == "owner" else "✅ верное",
        "Если это не так — отзови вход в «Доступ и коды»."))
    full = auth._with_tier(user)
    return {"ok": True, "token": token, **full, "role_label": auth.ROLE_LABELS[full["role"]],
            "tier_label": auth.TIER_LABELS[auth.tier(full)]}


_device_label = telegram.device_label


@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request) -> dict[str, bool]:
    """Публичный: обновления бота (кнопки «Одобрить»/«Отклонить», команды). Принимается только с секретом,
    который сервер сам передал Telegram в setWebhook."""
    secret = request.headers.get("x-telegram-bot-api-secret-token") or ""
    if not telegram.enabled() or not hmac.compare_digest(secret, telegram.webhook_secret()):
        raise HTTPException(403, "forbidden")
    try:
        await telegram.handle_update(await request.json())
    except Exception:  # noqa: BLE001 — Telegram повторяет запрос при ошибке, не зацикливаем
        log.exception("Telegram webhook: ошибка обработки")
    return {"ok": True}


@app.post("/api/auth/logout")
async def logout(request: Request) -> dict[str, bool]:
    """Выход этого устройства: токен входа удаляется на сервере."""
    token = auth.session_token_of(request.scope.get("headers") or [])
    if token:
        db.delete_auth_session(auth.token_hash(token))
        auth.invalidate_cache()
    return {"ok": True}


def _guard_key(request: Request) -> str:
    return auth.client_ip(request.scope.get("headers") or [], request.scope.get("client"))


def _guard_instance_fail(request: Request) -> bool:
    """Неудачная попытка входа в публичных эндпоинтах; True — IP только что заблокирован."""
    return auth.LIMITER.fail(_guard_key(request))


def _guard_blocked(request: Request) -> bool:
    return auth.LIMITER.blocked(_guard_key(request))


@app.get("/api/health")
async def health() -> dict[str, Any]:
    ollama_ok: Optional[bool] = None
    if llm.ollama_enabled():
        ollama_ok = False
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                r = await client.get(f"{config.OLLAMA_URL}/api/version")
                ollama_ok = r.status_code == 200
        except httpx.HTTPError:
            pass
    return {"status": "ok", "storage": db.STORAGE, **({"storage_warning": db.DB_FALLBACK} if db.DB_FALLBACK else {}),
            "cloud_mode": config.CLOUD_MODE, "ollama": ollama_ok,
            "gemini": llm.gemini_enabled(), "access_code": bool(config.ACCESS_CODE),
            "providers": (["gemini"] if llm.gemini_enabled() else []) + [p.id for p in llm.compat_providers()],
            "memory_max_chars": config.MEMORY_MAX_CHARS}


@app.get("/api/models")
async def list_models() -> dict[str, Any]:
    """Локальные модели Ollama + облачные (Gemini, DeepSeek, OpenRouter, OpenAI — у кого задан ключ).
    CLOUD_MODE: Ollama не опрашивается, в списке только облачные.
    Ollama недоступна локально: модель по умолчанию помечается offline, активными остаются облачные.
    tier: deep — «Стратегия и глубокий анализ», fast — быстрые; unavailable — почему модель сейчас пропускается."""
    gemini = llm.cloud_models()
    base = {"cloud_mode": config.CLOUD_MODE, "gemini": llm.gemini_enabled(), "cloud": bool(gemini)}
    if not llm.ollama_enabled():
        return {**base, "online": False, "default": llm.default_model(), "models": gemini}
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{config.OLLAMA_URL}/api/tags")
            r.raise_for_status()
            data = r.json()
        local = [
            {
                "name": m.get("name") or m.get("model"),
                "provider": "ollama",
                "size": m.get("size"),
                "family": (m.get("details") or {}).get("family"),
                "parameter_size": (m.get("details") or {}).get("parameter_size"),
            }
            for m in data.get("models", [])
        ]
        local.sort(key=lambda m: m["name"] or "")
        return {**base, "online": True, "default": config.DEFAULT_MODEL, "models": local + gemini}
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Ollama недоступна: %s", e)
        offline = [] if llm.is_cloud(config.DEFAULT_MODEL) else [
            {"name": config.DEFAULT_MODEL, "provider": "ollama", "offline": True}]
        default = config.DEFAULT_MODEL if not gemini else (
            config.DEFAULT_MODEL if llm.is_cloud(config.DEFAULT_MODEL) else gemini[0]["name"])
        return {**base, "online": False, "default": default, "models": offline + gemini, "error": str(e)}


# ───────────────────────── озвучка edge-tts ─────────────────────────

# Единственный диктор: ласковый «аниме»-пресет. Голос и интонация — из .env (TTS_VOICE/TTS_PITCH/TTS_RATE);
# клиент голос не выбирает, поэтому сохранённый в браузере старый диктор ни на что не влияет.
TTS_PRESET_ID = "anime"
TTS_VOICES = [{"id": TTS_PRESET_ID, "label": "Ласковый аниме-голос"}]
_TTS_VOICE_RE = re.compile(r"^[a-z]{2,3}-[A-Z]{2}-[A-Za-z]+Neural$")
_TTS_PROSODY_RE = re.compile(r"^[+-]\d{1,3}(%|Hz)$")
_tts_cache: "OrderedDict[str, bytes]" = OrderedDict()


class TTSRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    voice: Optional[str] = None
    pitch: Optional[str] = None
    rate: Optional[str] = None


@app.get("/api/tts/voices")
async def tts_voices() -> dict[str, Any]:
    try:
        import edge_tts  # noqa: F401
        available = True
    except ImportError:
        available = False
    return {"available": available, "default": TTS_PRESET_ID, "voices": TTS_VOICES}


@app.post("/api/tts")
async def tts(body: TTSRequest) -> Response:
    """Синтез речи нейроголосом Microsoft (edge-tts) → MP3. Работает на любом сервере, включая Linux."""
    try:
        import edge_tts
    except ImportError:
        raise HTTPException(503, "Озвучка edge-tts не установлена на сервере: pip install edge-tts")
    # voice/pitch/rate из запроса игнорируются: всегда единственный пресет сервера
    voice, pitch, rate = config.TTS_VOICE, config.TTS_PITCH, config.TTS_RATE
    if not _TTS_VOICE_RE.match(voice):
        raise HTTPException(422, "Неизвестный голос")
    if not (_TTS_PROSODY_RE.match(pitch) and pitch.endswith("Hz")) or not (
            _TTS_PROSODY_RE.match(rate) and rate.endswith("%")):
        raise HTTPException(422, "pitch — вида +6Hz, rate — вида +3%")
    text = clean_for_speech(body.text)  # без заголовка, служебных меток и разметки
    if not text:
        raise HTTPException(422, "В тексте нечего озвучивать")
    key = hashlib.sha256(f"{voice}|{pitch}|{rate}|{text}".encode()).hexdigest()
    audio = _tts_cache.get(key)
    if audio is None:
        last_error: Optional[BaseException] = None
        # сервис Microsoft иногда рвёт соединение до первого звука — пробуем ещё раз
        for attempt in range(3):
            try:
                buf = bytearray()
                communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
                async for chunk in communicate.stream():
                    if chunk.get("type") == "audio":
                        buf.extend(chunk["data"])
                if buf:
                    audio = bytes(buf)
                    break
            except Exception as e:  # noqa: BLE001
                last_error = e
                log.warning("edge-tts (%s), попытка %s: %r", voice, attempt + 1, e)
                await asyncio.sleep(0.6 * (attempt + 1))
        if audio is None:
            raise HTTPException(502, "Сервис озвучки Microsoft не ответил. Попробуй ещё раз или выбери "
                                     f"голос браузера. ({type(last_error).__name__ if last_error else 'нет звука'})")
        _tts_cache[key] = audio
        while len(_tts_cache) > 64:  # повторное «Озвучить» — мгновенно, память не пухнет
            _tts_cache.popitem(last=False)
    else:
        _tts_cache.move_to_end(key)
    return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "private, max-age=86400"})


class MemoryImportItem(BaseModel):
    category: str = "note"
    content: Optional[MemoryText] = None
    priority: int = Field(5, ge=1, le=10)
    pinned: bool = False
    scope: Literal["all", "trusted", "owner_only"] = "owner_only"
    url: LinkText = None
    link_title: Optional[str] = Field(None, max_length=300)
    link_note: Optional[str] = Field(None, max_length=5000)
    section: Optional[str] = Field(None, max_length=200)  # раздел из файла — только для предпросмотра


class MemoryImportIn(BaseModel):
    items: list[MemoryImportItem] = Field(max_length=5000)
    skip_duplicates: bool = True
    # принудительный отдел: все записи получают эту видимость, что бы ни было в файле
    target_scope: Optional[Literal["all", "trusted", "owner_only"]] = None
    dry_run: bool = False  # только посчитать: сколько новых, дублей, отклонённых и как легли по разделам


def _memory_title(text: str) -> str:
    return " ".join(text.strip().split("\n", 1)[0].split()).casefold()


def _memory_norm(text: str) -> str:
    return " ".join(text.split()).casefold()


@app.post("/api/memory/import")
async def memory_import(body: MemoryImportIn) -> dict[str, Any]:
    """Пакетный импорт записей (из JSON-файлов в окне «Долгая память»). Дубликаты — по тексту, заголовку
    или адресу ссылки. target_scope — принудительный отдел; dry_run — предпросмотр без записи."""
    _require_owner()
    total = sum(len(it.content or "") + len(it.link_note or "") for it in body.items)
    if total > config.MEMORY_IMPORT_MAX_CHARS:
        raise HTTPException(413, f"Слишком большой импорт: {total:,} символов, можно до "
                                 f"{config.MEMORY_IMPORT_MAX_CHARS:,}. Раздели файл на части.".replace(",", " "))
    existing = db.list_memory()
    seen_text = {_memory_norm(m["content"]) for m in existing}
    seen_title = {_memory_title(m["content"]) for m in existing}
    seen_url = {(m.get("url") or "").rstrip("/").casefold() for m in existing if m.get("url")}
    fresh, skipped, invalid = [], 0, 0
    by_section: dict[str, dict[str, int]] = {}
    for it in body.items:
        _check_category(it.category)
        rec = it.model_dump(exclude={"section"})
        if body.target_scope:
            rec["scope"] = body.target_scope
        if it.url or it.category == "link":
            url = clean_url(it.url)
            if not url:  # javascript:, data: и прочее — не импортируем
                invalid += 1
                continue
            rec.update(category="link", url=url, link_title=" ".join((it.link_title or "").split())[:300],
                       link_note=(it.link_note or "").strip(), content=link_content(url, it.link_title or "", it.link_note or ""))
        if not rec.get("content"):
            invalid += 1
            continue
        sec = by_section.setdefault(it.section or CATEGORY_LABELS.get(rec["category"], rec["category"]),
                                    {"total": 0, "new": 0})
        sec["total"] += 1
        norm, title = _memory_norm(rec["content"]), _memory_title(rec["content"])
        url_key = (rec.get("url") or "").rstrip("/").casefold()
        if body.skip_duplicates and (norm in seen_text or (len(title) >= 8 and title in seen_title)
                                     or (url_key and url_key in seen_url)):
            skipped += 1
            continue
        seen_text.add(norm)
        seen_title.add(title)
        if url_key:
            seen_url.add(url_key)
        sec["new"] += 1
        fresh.append(rec)
    added = len(fresh) if body.dry_run else db.create_memories(fresh)
    return {"added": added, "skipped": skipped, "invalid": invalid, "total": len(body.items),
            "dry_run": body.dry_run, "sections": by_section}


@app.get("/api/memory/categories")
async def memory_categories() -> dict[str, str]:
    return CATEGORY_LABELS


# ───────────────────────── права доступа ─────────────────────────

def _require_owner() -> None:
    if not auth.is_owner():
        raise HTTPException(403, "Это доступно только Командиру")


def _can_see(session: Optional[dict[str, Any]]) -> bool:
    if session is None:
        return False
    return auth.is_owner() or (session.get("owner_user_id") or "owner") == auth.current_user()["user_id"]


def _session_or_404(session_id: str) -> dict[str, Any]:
    session = db.get_session(session_id)
    if not _can_see(session):
        raise HTTPException(404, "Сессия не найдена")  # чужой чат — как будто его нет
    return session  # type: ignore[return-value]


def _with_owner(session: dict[str, Any]) -> dict[str, Any]:
    if (session.get("owner_user_id") or "owner") == "owner" and not session.get("owner_user_name"):
        return {**session, "owner_user_id": "owner", "owner_user_name": config.OWNER_NAME}
    return session


def _owner_fields() -> dict[str, str]:
    user = auth.current_user()
    return {"owner_user_id": user["user_id"], "owner_user_name": user["user_name"]}


# ───────────────────────── доступ и коды (только Командир) ─────────────────────────

@app.get("/api/admin/codes")
async def admin_codes_list() -> list[dict[str, Any]]:
    _require_owner()
    return db.list_access_codes()


@app.post("/api/admin/codes", status_code=201)
async def admin_codes_create(body: AccessCodeIn) -> dict[str, Any]:
    _require_owner()
    if not config.ACCESS_CODE:
        raise HTTPException(400, "Сначала задай ACCESS_CODE Командира — без него вход свободный и коды не нужны")
    if body.role == "friend":
        raise HTTPException(422, "Именные коды отключены: «свои» входят общим кодовым словом и кодом из Telegram. "
                                 "Подтверди человека в разделе «Свои».")
    name = auth.clean_name(body.user_name)
    if body.role == "friend" and not name:
        raise HTTPException(422, "Для именного кода нужно имя друга")
    code = (body.code or "").strip() or auth.new_code(name if body.role == "friend" else "GUEST")
    if not auth.CODE_RE.match(code):
        raise HTTPException(422, "Код: латиница, цифры, «-» и «_», до 64 символов")
    if body.code and (len(code.replace("-", "").replace("_", "")) < 12
                      or not re.search(r"[A-Za-z]", code) or not re.search(r"\d", code)):
        raise HTTPException(422, "Свой код — не короче 12 символов, с буквами и цифрами. "
                                 "Оставь поле пустым — сервер сгенерирует стойкий код.")
    if code == config.ACCESS_CODE:
        raise HTTPException(422, "Этот код уже занят Командиром")
    user_id = "guest"
    if body.role == "friend":
        # новый код для того же друга сохраняет его чаты: берём прежний user_id
        same = next((c for c in db.list_access_codes()
                     if c["role"] == "friend" and c["user_name"].casefold() == name.casefold()), None)
        # код для уже подтверждённого «своего» (например, из TRUSTED_NAMES) привязываем к его профилю
        prof = next((p for p in db.list_people() if p["name"].casefold() == name.casefold()), None)
        user_id = same["user_id"] if same else (prof["user_id"] if prof else auth.new_user_id())
    try:
        item = db.create_access_code(code, user_id, name or "Гость", body.role)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Такой код уже существует")
    if body.role == "friend":
        auth.ensure_person_for_friend(user_id, name)  # именной код выдаёт Командир — значит, «свой»
    auth.invalidate_cache()
    return item


# ───────────── «свои»: подтверждение, снятие статуса, Telegram, входы устройств (только Командир) ─────────────

class PersonIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    telegram_chat_id: str = Field("", max_length=32)


class PersonUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=40)
    status: Optional[Literal["trusted", "revoked"]] = None
    telegram_chat_id: Optional[str] = Field(None, max_length=32)


_CHAT_ID_RE = re.compile(r"^-?\d{3,20}$")


def _chat_id(raw: Optional[str]) -> str:
    value = (raw or "").strip()
    if value and not _CHAT_ID_RE.match(value):
        raise HTTPException(422, "chat_id Telegram — число (его видно в списке «Кто писал боту»)")
    return value


def _people_view() -> list[dict[str, Any]]:
    sessions = db.list_auth_sessions()
    codes = db.list_access_codes()
    traitors = auth.traitor_names()
    out = []
    for p in db.list_people():
        out.append({**p,
                    "sessions": sum(1 for x in sessions if x["user_id"] == p["user_id"]),
                    "codes": [c["code"] for c in codes if c["user_id"] == p["user_id"]],
                    "traitor": p["name"].casefold() in traitors,
                    "tier": "trusted" if p["status"] == "trusted" and p["name"].casefold() not in traitors
                    else "others"})
    return out


@app.get("/api/admin/people")
async def admin_people() -> dict[str, Any]:
    _require_owner()
    return {"people": _people_view(), "telegram": telegram.enabled(),
            "owner_telegram": bool(config.OWNER_TELEGRAM_CHAT_ID)}


@app.post("/api/admin/people", status_code=201)
async def admin_people_create(body: PersonIn) -> dict[str, Any]:
    """Подтвердить нового человека: он становится «своим» (вход — именной код или код из Telegram)."""
    _require_owner()
    name = auth.clean_name(body.name)
    if not name:
        raise HTTPException(422, "Нужно имя")
    if name.casefold() == config.OWNER_NAME.casefold():
        raise HTTPException(422, "Это имя Командира")
    if any(p["name"].casefold() == name.casefold() for p in db.list_people()):
        raise HTTPException(409, "Такой человек уже есть в списке — измени его статус")
    # если у человека уже был именной код — профиль на тот же user_id, чтобы сохранились его чаты
    same = next((c for c in db.list_access_codes()
                 if c["role"] == "friend" and c["user_name"].casefold() == name.casefold()), None)
    person = db.save_person(same["user_id"] if same else auth.new_user_id(), name, "trusted", _chat_id(body.telegram_chat_id))
    auth.invalidate_cache()
    return person


@app.patch("/api/admin/people/{user_id}")
async def admin_people_update(user_id: str, body: PersonUpdate) -> dict[str, Any]:
    """Подтвердить / снять статус «своего», переименовать, привязать Telegram. Снятие статуса сразу
    закрывает доступ и разлогинивает все его устройства."""
    _require_owner()
    cur = db.get_person(user_id)
    if not cur:
        raise HTTPException(404, "Человек не найден")
    name = auth.clean_name(body.name) if body.name is not None else cur["name"]
    status = body.status or cur["status"]
    chat = _chat_id(body.telegram_chat_id) if body.telegram_chat_id is not None else cur["telegram_chat_id"]
    person = db.save_person(user_id, name or cur["name"], status, chat)
    if status == "revoked" or (body.telegram_chat_id is not None and chat != cur["telegram_chat_id"]):
        db.delete_auth_sessions_of(user_id)
    auth.invalidate_cache()
    return person


@app.delete("/api/admin/people/{user_id}")
async def admin_people_delete(user_id: str) -> dict[str, bool]:
    _require_owner()
    for c in db.list_access_codes():  # именные коды удалённого человека тоже перестают работать
        if c["role"] == "friend" and c["user_id"] == user_id:
            db.delete_access_code(c["code"])
    if not db.delete_person(user_id):
        raise HTTPException(404, "Человек не найден")
    auth.invalidate_cache()
    return {"ok": True}


@app.get("/api/admin/telegram/chats")
async def admin_telegram_chats() -> list[dict[str, Any]]:
    """Кто недавно писал боту /start — чтобы привязать чат к профилю «своего»."""
    _require_owner()
    if not telegram.enabled():
        raise HTTPException(400, "Задай TELEGRAM_BOT_TOKEN в .env")
    return await telegram.recent_chats()


class TelegramTestIn(BaseModel):
    chat_id: str = Field(min_length=1, max_length=32)


@app.post("/api/admin/telegram/test")
async def admin_telegram_test(body: TelegramTestIn) -> dict[str, Any]:
    _require_owner()
    ok, why = await telegram.send(_chat_id(body.chat_id), "DARK · проверка связи: этот чат привязан ко входу.")
    if not ok:
        raise HTTPException(502, f"Telegram: {why}")
    return {"ok": True}


@app.get("/api/admin/sessions")
async def admin_sessions(request: Request) -> list[dict[str, Any]]:
    """Входы устройств: кто, с чего, когда. Токены не отдаём — только короткий id для отзыва."""
    _require_owner()
    mine = auth.session_token_of(request.scope.get("headers") or [])
    mine_hash = auth.token_hash(mine) if mine else ""
    return [{"id": x["token_hash"][:16], "user_id": x["user_id"], "role": x["role"], "user_name": x["user_name"],
             "device": _device_label(x["device"]), "created_at": x["created_at"], "last_seen": x["last_seen"],
             "expires_at": x["expires_at"], "current": x["token_hash"] == mine_hash}
            for x in db.list_auth_sessions()]


@app.delete("/api/admin/sessions/{sid}")
async def admin_sessions_delete(sid: str) -> dict[str, bool]:
    _require_owner()
    if not re.fullmatch(r"[0-9a-f]{16}", sid):
        raise HTTPException(404, "Вход не найден")
    hit = next((x for x in db.list_auth_sessions() if x["token_hash"].startswith(sid)), None)
    if not hit or not db.delete_auth_session(hit["token_hash"]):
        raise HTTPException(404, "Вход не найден")
    auth.invalidate_cache()
    return {"ok": True}


@app.delete("/api/admin/codes/{code}")
async def admin_codes_delete(code: str) -> dict[str, bool]:
    _require_owner()
    if not db.delete_access_code(code):
        raise HTTPException(404, "Код не найден")
    auth.invalidate_cache()
    return {"ok": True}


# ───────────────────────── журнал и отчёты (только Командир) ─────────────────────────

class MarkReviewedIn(BaseModel):
    ids: Optional[list[int]] = Field(None, max_length=5000)  # None — все непрочитанные
    incidents_only: bool = False


@app.get("/api/admin/activity")
async def admin_activity(incidents_only: bool = False, user_id: Optional[str] = None,
                         unreviewed_only: bool = False,
                         limit: int = Query(100, ge=1, le=1000)) -> list[dict[str, Any]]:
    _require_owner()
    items = db.list_activity(incidents_only=incidents_only, user_id=user_id or None,
                             unreviewed_only=unreviewed_only, limit=limit)
    titles = {s["id"]: s["title"] for s in db.list_sessions()}
    return [{**i, "chat_title": titles.get(i["chat_id"]), "chat_exists": i["chat_id"] in titles} for i in items]


@app.post("/api/admin/activity/mark-reviewed")
async def admin_activity_reviewed(body: MarkReviewedIn) -> dict[str, int]:
    _require_owner()
    marked = db.mark_activity_reviewed(body.ids, body.incidents_only)
    activity.invalidate()
    return {"marked": marked}


@app.get("/api/admin/activity/summary")
async def admin_activity_summary(days: int = Query(7, ge=1, le=365)) -> dict[str, Any]:
    _require_owner()
    return activity.summary(days=days)


# ───────────────────────── сессии ─────────────────────────

@app.get("/api/sessions")
@app.get("/api/chats")
async def sessions_list(all_users: bool = Query(False, alias="all")) -> list[dict[str, Any]]:
    """Свои чаты. Командир с ?all=true видит и ветки друзей и гостей."""
    me = auth.current_user()["user_id"]
    out = []
    for s in db.list_sessions():
        owner_id = s.get("owner_user_id") or "owner"
        if owner_id == me or (all_users and auth.is_owner()):
            out.append(_with_owner(s))
    return out


@app.post("/api/sessions", status_code=201)
async def sessions_create(body: SessionCreate) -> dict[str, Any]:
    if body.preset_id is not None and not db.get_preset(body.preset_id):
        raise HTTPException(404, "Пресет не найден")
    return db.create_session(body.title, body.model, body.preset_id, **_owner_fields())


@app.get("/api/sessions/{session_id}")
async def sessions_get(session_id: str) -> dict[str, Any]:
    session = _session_or_404(session_id)
    return {**_with_owner(session), "messages": db.get_messages(session_id)}


@app.patch("/api/sessions/{session_id}")
async def sessions_update(session_id: str, body: SessionUpdate) -> dict[str, Any]:
    _session_or_404(session_id)
    if body.preset_id is not None and not db.get_preset(body.preset_id):
        raise HTTPException(404, "Пресет не найден")
    session = db.update_session(session_id, body.model_dump(exclude_unset=True))
    if not session:
        raise HTTPException(404, "Сессия не найдена")
    return session


@app.delete("/api/sessions/{session_id}")
async def sessions_delete(session_id: str) -> dict[str, bool]:
    _session_or_404(session_id)
    if not db.delete_session(session_id):
        raise HTTPException(404, "Сессия не найдена")
    return {"ok": True}


@app.delete("/api/messages/{message_id}")
async def messages_delete(message_id: int) -> dict[str, bool]:
    msg = db.get_message(message_id)
    if msg is None or not _can_see(db.get_session(msg["session_id"])):
        raise HTTPException(404, "Сообщение не найдено")
    if not db.delete_message(message_id):
        raise HTTPException(404, "Сообщение не найдено")
    return {"ok": True}


# ───────────────────────── пресеты ─────────────────────────

@app.get("/api/presets")
async def presets_list() -> list[dict[str, Any]]:
    return db.list_presets()


@app.post("/api/presets", status_code=201)
async def presets_create(body: PresetIn) -> dict[str, Any]:
    _require_owner()
    try:
        return db.create_preset(body.name, body.system_prompt, body.temperature, body.top_p, body.is_default)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Пресет с таким именем уже существует")


@app.put("/api/presets/{preset_id}")
async def presets_update(preset_id: int, body: PresetUpdate) -> dict[str, Any]:
    _require_owner()
    try:
        preset = db.update_preset(preset_id, body.model_dump(exclude_unset=True))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Пресет с таким именем уже существует")
    if not preset:
        raise HTTPException(404, "Пресет не найден")
    return preset


@app.post("/api/presets/{preset_id}/reset")
async def presets_reset(preset_id: int) -> dict[str, Any]:
    _require_owner()
    preset = db.reset_preset(preset_id)
    if not preset:
        raise HTTPException(400, "Сбросить можно только встроенный пресет")
    return preset


@app.delete("/api/presets/{preset_id}")
async def presets_delete(preset_id: int) -> dict[str, bool]:
    _require_owner()
    try:
        ok = db.delete_preset(preset_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, "Пресет не найден")
    return {"ok": True}


# ───────────────────────── долгая память ─────────────────────────

@app.get("/api/memory")
async def memory_list(
    q: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    active_only: bool = Query(False),
    scope: Optional[Literal["owner_only", "trusted", "all"]] = Query(None),
    links_only: bool = Query(False),
    sort: Literal["access", "priority", "date_desc", "date_asc", "category"] = Query("access"),
) -> list[dict[str, Any]]:
    """Фильтры работают вместе: поиск (в т.ч. по адресу и заметке ссылки), категория, видимость, «только ссылки»."""
    items = db.list_memory(category=category or None, active_only=active_only)
    # тот же серверный фильтр, что и для контекста модели: «своим» — без «Секретно», гостям — ничего
    items = memory_visible(items, auth.tier())
    return sort_items(filter_items(items, scope=scope, links_only=links_only, q=q), sort)


@app.get("/api/memory/export")
async def memory_export(
    scope: Optional[Literal["owner_only", "trusted", "all"]] = Query(None),
    split: Literal["none", "scope", "category"] = Query("none"),
    category: Optional[str] = Query(None),
    links_only: bool = Query(False),
    sort: Literal["access", "priority", "date_desc", "date_asc", "category"] = Query("access"),
) -> Response:
    """Выгрузка «Долгой памяти» в JSON: весь архив или один отдел (уровень доступа), по разделам
    (scope / category) с метаданными раздела. Формат понимает импорт в окне «Долгая память»."""
    _require_owner()
    items = sort_items(filter_items(db.list_memory(category=category or None), scope=scope, links_only=links_only), sort)
    keys = ("category", "content", "priority", "pinned", "is_active", "scope", *LINK_FIELDS, "created_at", "updated_at")
    secs = [{**{k: v for k, v in sec.items() if k != "items"}, "count": len(sec["items"]),
             "items": [{k: m.get(k) for k in keys} for m in sec["items"]]} for sec in memory_sections(items, split)]
    payload = {"format": "dark-memory-export", "version": 2, "exported_at": db.now(), "app": "DARK чат",
               "filter": {"scope": scope, "split": split, "category": category, "links_only": links_only},
               "total": len(items), "sections": secs}
    name = f"dark-memory-{scope or 'all'}{'-' + split if split != 'none' else ''}-{time.strftime('%Y%m%d-%H%M')}.json"
    return Response(json.dumps(payload, ensure_ascii=False, indent=1), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/api/memory", status_code=201)
async def memory_create(body: MemoryIn) -> dict[str, Any]:
    _require_owner()
    _check_category(body.category)
    link = _link_fields(body.category, body.url, body.link_title, body.link_note)
    content = link_content(link["url"], link["link_title"], link["link_note"]) if link["url"] else body.content
    if not content:
        raise HTTPException(422, "Пустая запись")
    return db.create_memory(link.get("category") or body.category, content, body.priority, body.pinned,
                            body.is_active, body.source_message_id, scope=body.scope,
                            url=link["url"], link_title=link["link_title"], link_note=link["link_note"])


def _link_fields(category: Optional[str], url: Optional[str], title: Optional[str],
                 note: Optional[str]) -> dict[str, str]:
    """Поля ссылки: адрес строго http(s). Категория «Ссылка» без адреса или с опасной схемой — 422."""
    raw = (url or "").strip()
    if not raw and category != "link":
        return {"url": "", "link_title": "", "link_note": ""}
    clean = clean_url(raw)
    if not clean:
        raise HTTPException(422, "Адрес ссылки: только http:// или https:// с адресом сайта "
                                 "(javascript:, data: и другие схемы запрещены)")
    return {"url": clean, "link_title": " ".join((title or "").split())[:300],
            "link_note": (note or "").strip()[:5000], "category": "link"}


@app.post("/api/memory/from-message/{message_id}", status_code=201)
async def memory_from_message(message_id: int, category: str = "note") -> dict[str, Any]:
    _require_owner()
    _check_category(category)
    msg = db.get_message(message_id)
    if not msg:
        raise HTTPException(404, "Сообщение не найдено")
    return db.create_memory(category, msg["content"][:config.MEMORY_MAX_CHARS], source_message_id=message_id)


@app.put("/api/memory/{item_id}")
async def memory_update(item_id: int, body: MemoryUpdate) -> dict[str, Any]:
    _require_owner()
    _check_category(body.category)
    fields = body.model_dump(exclude_unset=True)
    cur = db.get_memory(item_id)
    if not cur:
        raise HTTPException(404, "Запись не найдена")
    category = fields.get("category") or cur["category"]
    if category == "link" or any(k in fields for k in LINK_FIELDS):
        merged = {k: fields[k] if k in fields else cur.get(k) for k in LINK_FIELDS}
        link = _link_fields(category, merged["url"], merged["link_title"], merged["link_note"])
        fields.update({k: link[k] for k in LINK_FIELDS})
        if link["url"]:
            fields["category"] = "link"
            fields["content"] = link_content(link["url"], link["link_title"], link["link_note"])
    item = db.update_memory(item_id, fields)
    if not item:
        raise HTTPException(404, "Запись не найдена")
    return item


@app.delete("/api/memory/{item_id}")
async def memory_delete(item_id: int) -> dict[str, bool]:
    _require_owner()
    if not db.delete_memory(item_id):
        raise HTTPException(404, "Запись не найдена")
    return {"ok": True}


@app.get("/api/memory/preview")
async def memory_preview(q: str = "", model: Optional[str] = None) -> dict[str, Any]:
    """Что именно попадёт в системный контекст для запроса q (с бюджетом памяти этой модели)."""
    tier = auth.tier()
    budget = _memory_budget(model)
    items = _fit_memory(select_memory([q], limit=_memory_limit(model), tier=tier), budget)
    return {"count": len(items), "budget_tokens": budget, "tier": tier,
            "block": format_memory_block(items, tier)}


# ───────────────────────── чат и разбор ─────────────────────────

def _sse(obj: dict[str, Any]) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


# уведомление о подмене модели для текущего запроса (показывается в чате событием notice)
_MODEL_NOTICE: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("dark_model_notice", default=None)
# сколько секунд заняла загрузка и отбор долгой памяти при последней сборке промпта (для журнала этапов)
_STAGE_MEMORY: contextvars.ContextVar[float] = contextvars.ContextVar("dark_stage_memory", default=0.0)


def _resolve_context(session_id: Optional[str], model: Optional[str], preset_id: Optional[int],
                     force_new: bool = False) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Возвращает (сессия, пресет, модель); создаёт сессию при необходимости."""
    session = None
    if session_id and not force_new:
        session = _session_or_404(session_id)

    preset = None
    for pid in (preset_id, session["preset_id"] if session else None):
        if pid is not None:
            preset = db.get_preset(pid)
            if preset:
                break
    if preset is None:
        preset = db.get_default_preset()
    if preset is None:
        raise HTTPException(500, "Нет ни одного пресета")

    chosen_model = model or (session["model"] if session else None) or llm.default_model()
    if config.CLOUD_MODE and not llm.is_cloud(chosen_model):
        # в облаке Ollama нет: старый чат с локальной моделью продолжаем на облачной — и честно говорим об этом
        _MODEL_NOTICE.set(f"«{chosen_model}» — локальная модель Ollama, а в облаке её нет. "
                          f"Отвечает {llm.default_model()}.")
        chosen_model = llm.default_model()

    if session is None:
        session = db.create_session(model=chosen_model, preset_id=preset["id"], **_owner_fields())
    elif session["model"] != chosen_model or session["preset_id"] != preset["id"]:
        session = db.update_session(session["id"], {"model": chosen_model, "preset_id": preset["id"]}) or session
    return session, preset, chosen_model


def _make_title(text: str) -> str:
    line = " ".join(text.replace("#", " ").replace("*", " ").split())
    return (line[:60] + "…") if len(line) > 60 else (line or db.DEFAULT_TITLE)


def _build_system(preset: dict[str, Any], query_texts: list[str], use_memory: bool,
                  extra: Optional[str], chat_context: Optional[str] = None,
                  model: Optional[str] = None) -> tuple[str, int]:
    user = auth.current_user()
    owner = auth.is_owner(user)
    tier = auth.tier(user)  # owner / trusted / others — посчитан сервером при входе, а не взят из чата
    guest = tier == "others"
    # гостю: сервер сам замечает имя/прозвище Командира в сообщении, а в промпт его не кладёт
    mentions_owner = guest and mentions_any(" ".join(query_texts), [config.OWNER_NAME, *config.OWNER_ALIASES])
    # кто сейчас пишет, что ему открыто и протоколы — сразу после базовых правил DARK
    parts = [preset["system_prompt"].strip(), CORE_RULES.strip(),
             interlocutor_block(user, config.OWNER_NAME, config.OWNER_BRIEF if not guest else "",
                                tuple(config.OWNER_ALIASES), mentions_owner),
             capabilities_block(tier, bool(model) and llm.supports_images(model or ""))]
    if chat_context:
        # сводка начала чата меняется редко — ставим её до переменной части (память/инструкции)
        parts.append(chat_context.strip())
    mem_count = 0
    if use_memory and not guest:  # гостям долгая память не выдаётся совсем (memory.visible → [])
        # имя собеседника тоже запрос: досье на него поднимется из памяти
        queries = list(query_texts) + ([user["user_name"]] if not owner and user.get("user_name") else [])
        # видимость — серверный фильтр по уровню доступа; у больших моделей — весь доступный архив
        t0 = time.monotonic()
        items = select_memory(queries, limit=_memory_limit(model), tier=tier)
        # длинные записи не должны вытеснить историю и файлы: у блока памяти свой бюджет в окне модели
        items = _fit_memory(items, _memory_budget(model))
        _STAGE_MEMORY.set(time.monotonic() - t0)
        mem_count = len(items)
        block = format_memory_block(items, tier)
        if block:
            parts.append(block)
    if owner and auth.current_user() is user and config.ACCESS_CODE:
        # Командиру — свежая разведсводка: кто заходил и какие были выпады
        intel = activity.intel_block(big_context=llm.context_window(model or "") >= 32000)
        if intel:
            parts.append(intel)
    if extra:
        parts.append(extra.strip())
    if model and llm.is_cloud(model):
        # облачная модель любит тон «вежливого психолога» — жёстко держим стиль DARK
        parts.append(GEMINI_RULES.strip())
    if tier == "trusted":
        parts.append(TRUSTED_STYLE)
    if guest:
        # пресеты редактирует Командир — вдруг в них есть его имя: гостю его не показываем ни в каком виде
        parts = [_scrub_owner(p) for p in parts]
    # малые модели (3b) лучше держат правило, стоящее последним
    parts.append(STYLE_REMINDER)
    return "\n\n".join(parts), mem_count


def _scrub_owner(text: str) -> str:
    for n in sorted({config.OWNER_NAME, *config.OWNER_ALIASES}, key=len, reverse=True):
        if n:
            text = re.sub(name_pattern(n), "создатель", text, flags=re.IGNORECASE)
    return text


def _memory_limit(model: Optional[str]) -> Optional[int]:
    """Сколько записей памяти отбирать: у больших облачных моделей — весь доступный архив
    (дальше его ограничивает только бюджет токенов), у малой локальной — MEMORY_LIMIT самых нужных."""
    if llm.context_window(model or llm.default_model()) < 32000:
        return None  # малая локальная модель — MEMORY_LIMIT самых нужных
    return config.MEMORY_PROMPT_LIMIT if config.MEMORY_PROMPT_LIMIT > 0 else 5000


def _memory_budget(model: Optional[str]) -> int:
    """Сколько токенов может занять блок долгой памяти в системном промпте этой модели."""
    if config.MEMORY_BUDGET_TOKENS > 0:
        return config.MEMORY_BUDGET_TOKENS
    window = llm.context_window(model or llm.default_model())
    share = config.MEMORY_BUDGET_SHARE if window >= 32000 else config.MEMORY_BUDGET_SHARE_SMALL
    budget = max(300, int(window * share))
    if config.MEMORY_PROMPT_MAX_CHARS > 0:
        # предел в символах: ~2.3 символа кириллицы на токен (как в _approx_tokens)
        budget = min(budget, max(300, int(config.MEMORY_PROMPT_MAX_CHARS / 2.3)))
    return budget


MEMORY_MIN_PART_TOKENS = 120  # короче — запись не информативна, лучше не брать её совсем


def _fit_memory(items: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
    """Укладывает отобранные записи (закреплённые и самые важные — первыми) в бюджет токенов.
    Сначала берутся целиком все, что влезают (по порядку важности); остаток делится между длинными —
    они сокращаются (начало + конец) с пометкой о полной длине; совсем без места — пропускаются.
    Порядок записей в блоке сохраняется."""
    costs = [_approx_tokens(it["content"]) + 8 for it in items]
    whole: set[int] = set()
    left = budget
    for i, cost in enumerate(costs):
        if cost <= left:
            whole.add(i)
            left -= cost
    long_ones = [i for i in range(len(items)) if i not in whole]
    clipped: dict[int, dict[str, Any]] = {}
    for n, i in enumerate(long_ones):
        room = left // (len(long_ones) - n) - 30  # поровну между оставшимися длинными
        if room < MEMORY_MIN_PART_TOKENS:
            room = left - 30  # на всех не хватает — достаётся важнейшим
        if room < MEMORY_MIN_PART_TOKENS:
            break
        text = _clip_tokens(items[i]["content"], room)
        clipped[i] = {**items[i], "content": f"{text}\n(запись сокращена для контекста: полностью "
                                              f"{len(items[i]['content'])} симв.)"}
        left -= _approx_tokens(text) + 30
    return [items[i] if i in whole else clipped[i] for i in range(len(items)) if i in whole or i in clipped]


def _approx_tokens(text: str) -> int:
    """Грубая оценка токенов для qwen: кириллица ~2.3 симв/токен, латиница ~4
    (сверено с prompt_eval_count Ollama — оценка чуть с запасом)."""
    cyr = sum(1 for ch in text if "Ѐ" <= ch <= "ӿ")
    return int(cyr / 2.3 + (len(text) - cyr) / 4) + 4


def _fit_history(history: list[dict[str, Any]], system_prompt: str,
                 model: Optional[str] = None) -> list[dict[str, Any]]:
    """Оставляет самые свежие сообщения, которые помещаются в окно NUM_CTX
    (за вычетом системного промпта и резерва под ответ). Последнее сообщение — всегда."""
    budget = llm.context_window(model or "") - config.RESPONSE_RESERVE - _approx_tokens(system_prompt)
    kept: list[dict[str, Any]] = []
    used = 0
    for msg in reversed(history):
        cost = _approx_tokens(msg["content"])
        if kept and used + cost > budget:
            break
        kept.append(msg)
        used += cost
    kept.reverse()
    # история для модели должна начинаться с реплики пользователя
    while len(kept) > 1 and kept[0]["role"] != "user":
        kept.pop(0)
    return kept


# ─────────── память чата: весь диалог = сводка начала + хвост целиком ───────────

FIRST_MSG_MAX_TOKENS = 400        # первое сообщение чата дословно (если уже ушло в сводку)
ASSISTANT_IN_SUMMARY_TOKENS = 150  # от длинных ответов DARK для сводки достаточно начала
PART_MAX_TOKENS = 260              # пересказ одной порции старых сообщений
_fold_locks: dict[str, asyncio.Lock] = {}


def _clip_tokens(text: str, max_tokens: int) -> str:
    """Обрезает текст примерно до max_tokens, сохраняя начало и конец."""
    tokens = _approx_tokens(text)
    if tokens <= max_tokens:
        return text
    keep = max(40, int(len(text) * max_tokens / tokens))
    head = int(keep * 0.7)
    return f"{text[:head].rstrip()} […] {text[len(text) - (keep - head):].lstrip()}"


def _attach_budget(model: Optional[str]) -> int:
    """Сколько токенов файлы одного сообщения могут занять в контексте этой модели."""
    window = llm.context_window(model or llm.default_model())
    room = window - config.RESPONSE_RESERVE - config.ATTACH_PROMPT_RESERVE
    return max(300, int(room * config.ATTACH_CONTEXT_SHARE))


def _for_model(msg: dict[str, Any], model: Optional[str], with_images: bool = True) -> dict[str, Any]:
    """Копия сообщения, где к словам человека добавлено содержимое прикреплённых файлов.
    Картинки для Gemini — в поле images (байты + mimeType), в текст идёт только пометка."""
    if not msg.get("attachments"):
        return msg
    vision = bool(model) and llm.supports_images(model or "")
    images = [{"mime": a["mime"], "data": a["data"]} for a in msg["attachments"]
              if att_mod.is_image(a) and a.get("data")] if vision and with_images else []
    out = {**msg, "content": att_mod.model_text(msg["content"], msg["attachments"], _attach_budget(model),
                                                _clip_tokens, _approx_tokens, vision=vision,
                                                images_sent=bool(images))}
    if images:
        out["images"] = images
    return out


def _with_recent_images(messages: list[dict[str, Any]], model: Optional[str]) -> list[dict[str, Any]]:
    """История для модели: картинки получают только последние IMAGES_IN_CONTEXT штук — запрос не раздувается."""
    left = config.IMAGES_IN_CONTEXT
    out = []
    for m in reversed(messages):
        n = sum(1 for a in m.get("attachments") or [] if att_mod.is_image(a))
        out.append(_for_model(m, model, with_images=left > 0))
        left -= n
    return list(reversed(out))


def _chat_context_block(session_id: str, summary: str, upto: int,
                        model: Optional[str] = None) -> Optional[str]:
    if upto <= 0:
        return None
    parts = [CHAT_SUMMARY_HEADER]
    first = db.get_first_user_message(session_id)
    first = _for_model(first, model) if first else first
    if first and first["id"] <= upto:
        parts.append("Первое сообщение человека в этом чате (дословно):\n«"
                     + _clip_tokens(first["content"].strip(), FIRST_MSG_MAX_TOKENS) + "»")
    if summary.strip():
        parts.append("Сводка ранних сообщений:\n" + summary.strip())
    return "\n\n".join(parts)


def _plan_context(session_id: str, preset: dict[str, Any], use_memory: bool,
                  extra: Optional[str], model: str) -> dict[str, Any]:
    """Собирает контекст: сводка начала чата + все сообщения после неё.
    Если хвост не влезает в окно — возвращает в fold самые старые сообщения для сжатия."""
    sess = db.get_session(session_id) or {}
    summary, upto = sess.get("chat_summary") or "", int(sess.get("summary_upto") or 0)
    history = _with_recent_images(db.get_messages_after(session_id, upto), model)
    ctx_block = _chat_context_block(session_id, summary, upto, model)
    system, mem_count = _build_system(preset, [m["content"] for m in history[-4:]],
                                      use_memory, extra, ctx_block, model)
    plan = {"system": system, "history": history, "mem_count": mem_count, "fold": [],
            "summary": summary, "upto": upto}
    window = llm.context_window(model)
    budget = window - config.RESPONSE_RESERVE - _approx_tokens(system)
    costs = [_approx_tokens(m["content"]) for m in history]
    if sum(costs) <= budget:
        return plan

    # Хвост не влезает: сжимаем старые сообщения с запасом, чтобы следующее сжатие было не скоро.
    ctx_now = _approx_tokens(ctx_block) if ctx_block else 0
    ctx_future = (_approx_tokens(CHAT_SUMMARY_HEADER) + config.SUMMARY_MAX_TOKENS + PART_MAX_TOKENS
                  + FIRST_MSG_MAX_TOKENS + 40)
    room = window - config.RESPONSE_RESERVE - (_approx_tokens(system) - ctx_now) - ctx_future
    target = max(256, int(room * config.SUMMARY_KEEP_RATIO))
    keep_from, used = len(history) - 1, costs[-1]
    while keep_from > 0 and used + costs[keep_from - 1] <= target:
        keep_from -= 1
        used += costs[keep_from]
    while keep_from < len(history) - 1 and history[keep_from]["role"] != "user":
        keep_from += 1  # хвост для модели начинается с реплики человека
    plan["fold"] = history[:keep_from]
    if not plan["fold"]:  # одно гигантское сообщение — сжимать нечего, режем как раньше
        plan["history"] = _fit_history(history, system, model)
    return plan


def _summary_line(msg: dict[str, Any], limit: int) -> str:
    if msg["role"] == "user":
        return "[Человек]: " + _clip_tokens(msg["content"].strip(), limit)
    return "[DARK]: " + _clip_tokens(msg["content"].strip(), min(limit, ASSISTANT_IN_SUMMARY_TOKENS))


async def _llm_once(system: str, user: str, model: str, max_tokens: int) -> Optional[str]:
    return await llm.complete(model, system, user, max_tokens=max_tokens, temperature=0.2)


async def _fold_messages(session_id: str, fold: list[dict[str, Any]], model: str) -> bool:
    """Сжимает сообщения fold в накопительную сводку чата.
    Каждая порция пересказывается отдельно и дописывается в конец сводки (малая модель не
    теряет старое, как при переписывании целиком); когда сводка перерастает лимит — она ужимается.
    Прогресс сохраняется в БД после каждой порции."""
    lock = _fold_locks.setdefault(session_id, asyncio.Lock())
    async with lock:
        sess = db.get_session(session_id) or {}
        summary, upto = sess.get("chat_summary") or "", int(sess.get("summary_upto") or 0)
        pending = [m for m in fold if m["id"] > upto]  # параллельный запрос мог уже сжать часть
        part_system = SUMMARIZE_SYSTEM.format(max_words=int(PART_MAX_TOKENS * 0.4))
        # порция под окно модели; у Gemini окно огромное — но порции всё равно разумные
        room = min(llm.context_window(model), 24000) - _approx_tokens(part_system) - PART_MAX_TOKENS - 200
        while pending:
            lines, used, last_id = [], 0, upto
            for m in pending:
                line = _summary_line(m, int(room * 0.9))
                cost = _approx_tokens(line)
                if lines and used + cost > room:
                    break
                lines.append(line)
                used += cost
                last_id = m["id"]
            part = await _llm_once(part_system, "Старые сообщения чата по порядку:\n\n" + "\n\n".join(lines),
                                   model, PART_MAX_TOKENS)
            if part is None:
                return False
            summary = f"{summary}\n{part}".strip() if summary else part
            if _approx_tokens(summary) > config.SUMMARY_MAX_TOKENS:
                target = int(config.SUMMARY_MAX_TOKENS * 0.6)
                compact = await _llm_once(COMPACT_SYSTEM.format(max_words=int(target * 0.4)), summary,
                                          model, target + 100)
                # ужатие не удалось или модель выкинула почти всё — оставляем свежую часть сводки
                if compact and _approx_tokens(compact) > target * 0.25:
                    summary = compact
                else:
                    summary = _clip_tokens(summary, config.SUMMARY_MAX_TOKENS)
            upto = last_id
            db.set_session_summary(session_id, summary, upto)
            log.info("Сводка чата %s: сжато до сообщения #%s (%s ток.)", session_id[:8], upto,
                     _approx_tokens(summary))
            pending = [m for m in pending if m["id"] > upto]
        return True


async def _classify_conversation(text: str, model: str) -> Optional[str]:
    """Шаг 1 разбора: «casual» (бытовуха), «conflict» или None, если модель не ответила."""
    answer = await llm.complete(model, CLASSIFY_SYSTEM, text[:6000], max_tokens=6, temperature=0,
                                timeout=min(90.0, config.FIRST_TOKEN_TIMEOUT))
    if answer is None:
        log.warning("Классификатор переписки не ответил (%s)", model)
        return None
    answer = answer.upper()
    if "КОНФЛИКТ" in answer or "CONFLICT" in answer:
        return "conflict"
    if "БЫТ" in answer or "CASUAL" in answer:
        return "casual"
    log.warning("Классификатор вернул непонятный ответ: %r", answer)
    return None


async def _conversation_mode(text: str, model: str) -> tuple[str, Optional[str], dict[str, Any]]:
    """Шаг 2: инструкция и параметры генерации под тип переписки."""
    if llm.is_cloud(model):
        # облачная модель сама отличает бытовуху от конфликта (плюс GEMINI_RULES); отдельный запрос-классификатор
        # съел бы лишний запрос из дневной квоты бесплатного ключа
        return ANALYSIS_INSTRUCTIONS, "auto", {"analysis": True}  # глубина — llm.thinking_for()
    mode = await _classify_conversation(text, model)
    if mode == "casual":
        # короткая выжимка: ограничиваем длину и обрываем, если модель начнёт «продолжать» чат
        return CASUAL_INSTRUCTIONS, mode, {"num_predict": 220, "max_output_tokens": 2048,
                                           "stop": ["\nuser", "\nЯ:", "<|im_start|>"]}
    if mode == "conflict":
        return CONFLICT_INSTRUCTIONS, mode, {"analysis": True}
    return ANALYSIS_INSTRUCTIONS, "auto", {}


def _stage_line(stage: dict[str, Optional[float]]) -> str:
    names = {"context": "контекст", "memory": "память", "first_token": "первый токен",
             "model": "модель", "save": "сохранение"}
    return ", ".join(f"{names[k]} {v:.2f} с" for k, v in stage.items() if v is not None)


def _stream_reply(session: dict[str, Any], preset: dict[str, Any], model: str, user_content: str,
                  kind: str, use_memory: bool, extra_system: Optional[str] = None,
                  temperature: Optional[float] = None, top_p: Optional[float] = None,
                  title_hint: Optional[str] = None, classify_text: Optional[str] = None,
                  attachments: Optional[list[dict[str, Any]]] = None,
                  strict_model: bool = False) -> StreamingResponse:
    """Сохраняет вопрос и стримит ответ. Всё долгое (классификация переписки, сжатие начала чата,
    ожидание Ollama) идёт внутри стрима: клиент сразу получает события и не висит молча.
    Любая ошибка превращается в SSE-событие error, после которого стрим закрывается."""
    session_id = session["id"]
    speaker = auth.current_user()  # кто пишет: для журнала друзей и гостей
    notice = _MODEL_NOTICE.get()
    _MODEL_NOTICE.set(None)  # соединение keep-alive обслуживает и следующие запросы — не протаскиваем
    user_msg_id = db.add_message(session_id, "user", user_content, kind=kind, attachments=attachments)

    title = session["title"]
    if title == db.DEFAULT_TITLE:
        title = _make_title(title_hint or user_content)
        db.update_session(session_id, {"title": title})

    async def wait_with_pings(coro: Any, status: Optional[str] = None) -> AsyncIterator[Any]:
        """Выполняет coro, раз в 10 с отдавая клиенту ping; последним элементом — результат."""
        task = asyncio.create_task(coro)
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=10)
                if not task.done():
                    yield ": ping\n\n"
            yield ("result", task.result())
        finally:
            if not task.done():
                task.cancel()

    async def pump(system: str, history: list[dict[str, Any]], opts: dict[str, Any],
                   queue: asyncio.Queue) -> None:
        """Читает поток модели (Ollama или Gemini) и складывает события в очередь, в конце — end."""
        try:
            async for event in llm.stream_chat(
                model, system, history,
                temperature=preset["temperature"] if temperature is None else temperature,
                top_p=preset["top_p"] if top_p is None else top_p,
                options=opts,
            ):
                await queue.put(event)
                if event[0] in ("done", "error"):
                    return
            await queue.put(("error", "Модель оборвала ответ"))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — любая неожиданность должна дойти до клиента
            log.exception("Сбой при чтении ответа модели")
            await queue.put(("error", f"Внутренняя ошибка сервера: {e}"))
        finally:
            queue.put_nowait(("end", None))

    async def generate() -> AsyncIterator[str]:
        parts: list[str] = []
        assistant_id: Optional[int] = None
        used_model = model  # может смениться при фоллбэке Gemini
        pump_task: Optional[asyncio.Task] = None
        error: Optional[str] = None
        stats: dict[str, Any] = {}
        markers = activity.MarkerFilter()  # [INCIDENT: …] вырезается из потока, собеседник его не видит
        # длительность этапов, секунды — в журнал после ответа
        t_begin = time.monotonic()
        switches: list[str] = []
        stats_switches: list[dict[str, str]] = []  # причины фолбэка — в метаданные ответа (done.stats)
        stage: dict[str, Optional[float]] = {"context": None, "memory": None, "first_token": None,
                                             "model": None, "save": None}
        try:
            try:
                yield _sse({
                    "type": "meta",
                    "session_id": session_id,
                    "title": title,
                    "user_message_id": user_msg_id,
                    "model": model,
                    "preset_id": preset["id"],
                })
                if notice:
                    yield _sse({"type": "notice", "message": notice})
                if any(att_mod.is_image(a) for a in attachments or []) and not llm.supports_images(model):
                    yield _sse({"type": "notice", "message":
                                f"{model} не умеет смотреть картинки — DARK увидит только имя файла. "
                                "Для фото и скриншотов выбери модель с пометкой 👁 (Gemini, Claude, GPT…)."})

                # 1) переписка: бытовуха или конфликт (короткий отдельный запрос к модели)
                extra, mode, opts = extra_system, None, {}
                if classify_text:
                    yield _sse({"type": "status", "message": "Читаю переписку…"})
                    async for item in wait_with_pings(_conversation_mode(classify_text, model)):
                        if isinstance(item, tuple):
                            extra, mode, opts = item[1]
                        else:
                            yield item

                # 2) контекст: весь чат; что не влезает в окно — сжимаем в сводку
                t_ctx = time.monotonic()
                plan = _plan_context(session_id, preset, use_memory, extra, model)
                stage["memory"] = _STAGE_MEMORY.get()
                for _ in range(3):
                    if not plan["fold"]:
                        break
                    yield _sse({"type": "status", "message": "Сжимаю начало чата в сводку, чтобы ничего не забыть…"})
                    ok = False
                    try:
                        async for item in wait_with_pings(_fold_messages(session_id, plan["fold"], model)):
                            if isinstance(item, tuple):
                                ok = item[1]
                            else:
                                yield item
                    except Exception:  # noqa: BLE001 — без сводки ответим по обрезанной истории
                        log.exception("Сжатие начала чата не удалось")
                    plan = _plan_context(session_id, preset, use_memory, extra, model)
                    if not ok:
                        break
                if plan["fold"]:  # сводку собрать не вышло — хотя бы не переполняем окно
                    plan["history"] = _fit_history(plan["history"], plan["system"], model)
                history = plan["history"]
                stage["context"] = time.monotonic() - t_ctx
                yield _sse({
                    "type": "context",
                    "memory_used": plan["mem_count"],
                    "analysis_mode": mode,
                    "summarized_upto": plan["upto"],
                    "summary_used": plan["upto"] > 0,
                    "in_window": len(history),
                })

                # 3) ответ модели: читаем поток в отдельной задаче, чтобы видеть «тишину»
                queue: asyncio.Queue = asyncio.Queue()
                pump_task = asyncio.create_task(pump(plan["system"], history,
                                                     {**(opts or {}), "strict_model": strict_model}, queue))
                loop = asyncio.get_running_loop()
                started = loop.time()
                t_model = time.monotonic()
                while True:
                    try:
                        kind_, value = await asyncio.wait_for(queue.get(), timeout=10)
                    except asyncio.TimeoutError:
                        waited = int(loop.time() - started)
                        if not parts:
                            cloud = llm.is_cloud(model)
                            who = llm.provider_label(used_model)
                            if waited >= (llm.first_token_timeout(used_model) + 10 if cloud else config.FIRST_TOKEN_TIMEOUT):
                                error = (f"{who} не начал отвечать за {waited} с — проверь интернет или выбери "
                                         "другую модель." if cloud else
                                         f"Модель не начала отвечать за {waited} с. Ollama занята другим запросом "
                                         "или не может загрузить модель — проверь «ollama ps» и попробуй ещё раз.")
                                break
                            if waited >= 20:
                                yield _sse({"type": "status", "message": (
                                    f"Жду ответ {who} ({waited} с): модель думает над длинным контекстом…" if cloud else
                                    f"Жду модель ({waited} с): Ollama загружает её или считает длинный контекст…")})
                        yield ": ping\n\n"
                        continue
                    if kind_ == "token":
                        if stage["first_token"] is None:
                            stage["first_token"] = time.monotonic() - t_model
                        clean = markers.feed(value)
                        if clean:
                            parts.append(clean)
                            yield _sse({"type": "token", "content": clean})
                    elif kind_ == "switch":
                        # облако: лимит/перегрузка/нет средств — сервер сам перешёл на следующую модель
                        used_model = value["to"]
                        code = f" [{value['code']}]" if value.get("code") else ""
                        switches.append(f"{value['from']}→{value['to']} ({value['reason']}{code})")
                        yield _sse({"type": "status", "message":
                                    f"{value['from']}: {value['reason']} — переключаюсь на {value['to']}…"})
                        stats_switches.append({"from": value["from"], "to": value["to"],
                                               "reason": value["reason"], "code": value.get("code", "")})
                        yield _sse({"type": "model_switch", **value})
                    elif kind_ == "status":
                        # повтор после таймаута — ожидание первого токена начинается заново
                        started = loop.time()
                        yield _sse({"type": "status", "message": value})
                    elif kind_ == "done":
                        stats = {**value, "switches": stats_switches} if stats_switches else value
                    elif kind_ == "error":
                        error = value
                    elif kind_ == "end":
                        break
                stage["model"] = time.monotonic() - t_model
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — интерфейс не должен висеть ни при какой ошибке
                log.exception("Сбой при подготовке ответа")
                error = f"Внутренняя ошибка сервера: {e}"

            tail = markers.flush()
            if tail:
                parts.append(tail)
                yield _sse({"type": "token", "content": tail})
            # итог: сохраняем ответ и обязательно закрываем стрим событием error или done
            text = activity.strip_markers("".join(parts)).strip()
            t_save = time.monotonic()
            if text:
                assistant_id = db.add_message(session_id, "assistant", text, kind=kind, model=used_model)
                activity.record(speaker, session_id, user_content, text, markers.reasons, kind)
            stage["save"] = time.monotonic() - t_save
            log.info("Ответ: модель %s%s; %s; всего %.2f с; символов %d%s", used_model,
                     f" (фолбэк: {', '.join(switches)})" if switches else "",
                     _stage_line(stage), time.monotonic() - t_begin, len(text), "; ОШИБКА" if error else "")
            if error and not text:
                # ответа нет — убираем сообщение пользователя, чтобы его можно было отправить повторно
                db.delete_message(user_msg_id)
                yield _sse({"type": "error", "message": error, "user_message_removed": True})
                return
            if error:
                yield _sse({"type": "error", "message": error, "user_message_removed": False})
            yield _sse({"type": "done", "assistant_message_id": assistant_id, "stats": stats})
        finally:
            if pump_task is not None and not pump_task.done():
                pump_task.cancel()  # клиент ушёл — Ollama больше не нужна
            # клиент оборвал соединение (кнопка «Стоп») — сохраняем то, что успели сгенерировать
            if assistant_id is None:
                partial = activity.strip_markers("".join(parts)).strip()
                if partial and not error:
                    db.add_message(session_id, "assistant", partial + "\n\n_[ответ прерван]_",
                                   kind=kind, model=used_model)
                    activity.record(speaker, session_id, user_content, partial, markers.reasons, kind)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        # no-transform: прокси (Render/Cloudflare) не должны сжимать и копить поток до конца
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.post("/api/chat/stream")
async def chat_stream(body: ChatRequest) -> StreamingResponse:
    message = body.message.strip()
    try:
        files = att_mod.normalize(body.attachments)
    except AttachmentError as e:
        raise HTTPException(422, str(e))
    if not message and not files:
        raise HTTPException(422, "Пустое сообщение")
    session, preset, model = _resolve_context(body.session_id, body.model, body.preset_id)
    # переписка, вставленная прямо в чат (или прикреплённая текстом): сначала определяем, бытовуха это или конфликт
    # переписку ищем в тексте и в .txt/.md; логи (.log) — это журнал, а не диалог, их не классифицируем
    probe = message + "\n\n" + "\n\n".join(f["content"][:20000] for f in files if f["ext"] in ("txt", "md"))
    hint = message or ("Файл: " + ", ".join(f["name"] for f in files))
    return _stream_reply(session, preset, model, message, kind="chat", use_memory=body.use_memory,
                         temperature=body.temperature, top_p=body.top_p, title_hint=hint,
                         classify_text=probe.strip() if looks_like_conversation(probe) else None,
                         attachments=files, strict_model=body.strict_model)


@app.post("/api/analyze/stream")
async def analyze_stream(body: AnalyzeRequest) -> StreamingResponse:
    session, preset, model = _resolve_context(body.session_id, body.model, body.preset_id,
                                              force_new=body.new_session)
    content = build_analysis_message(body.conversation, body.goal, body.context)
    hint = f"Разбор: {body.goal.strip()}" if body.goal.strip() else "Разбор переписки"
    to_classify = body.conversation.strip()
    if body.goal.strip() or body.context.strip():
        to_classify += f"\n\n(Цель человека: {body.goal.strip() or 'не указана'}. Контекст: {body.context.strip() or 'нет'})"
    return _stream_reply(session, preset, model, content, kind="analysis", use_memory=body.use_memory,
                         title_hint=hint, classify_text=to_classify, strict_model=body.strict_model)


# ───────────────────────── экспорт и импорт чатов (JSON) ─────────────────────────

EXPORT_FORMAT = "dark-chat-export"
MESSAGE_EXPORT_KEYS = ("id", "role", "content", "kind", "model", "attachments", "created_at")


class ExportRequest(BaseModel):
    chat_ids: Optional[list[str]] = Field(None, max_length=10_000)  # None — все чаты
    include_memory: bool = False


class ImportRequest(BaseModel):
    format: Optional[str] = None
    version: Optional[int] = None
    chats: list[dict[str, Any]] = Field(default_factory=list)
    memory: list[dict[str, Any]] = Field(default_factory=list)


def _export_payload(chat_ids: Optional[list[str]], include_memory: bool) -> dict[str, Any]:
    sessions = [s for s in db.list_sessions() if _can_see(s)]  # друг/гость — только свои чаты
    if not auth.is_owner():
        include_memory = False  # «Долгая память» Командира наружу не уходит
    if chat_ids is not None:
        wanted = set(chat_ids)
        sessions = [s for s in sessions if s["id"] in wanted]
        if not sessions:
            raise HTTPException(404, "Выбранные чаты не найдены")
    presets = {p["id"]: p["name"] for p in db.list_presets()}
    chats = []
    for s in sessions:
        chats.append({
            "id": s["id"], "title": s["title"], "model": s["model"], "preset_id": s["preset_id"],
            "owner_user_id": s.get("owner_user_id") or "owner", "owner_user_name": _with_owner(s)["owner_user_name"],
            "preset_name": presets.get(s["preset_id"]), "chat_summary": s.get("chat_summary") or "",
            "summary_upto": s.get("summary_upto") or 0, "created_at": s["created_at"], "updated_at": s["updated_at"],
            "messages": [{k: m.get(k) for k in MESSAGE_EXPORT_KEYS} for m in db.get_messages(s["id"])],
        })
    payload: dict[str, Any] = {"format": EXPORT_FORMAT, "version": 1, "exported_at": db.now(),
                               "app": "DARK чат", "chats": chats}
    if include_memory:
        payload["memory"] = db.list_memory()
    return payload


def _export_response(payload: dict[str, Any], selected: bool) -> Response:
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    name = f"dark-chat-{'selected' if selected else 'all'}-{stamp}.json"
    return Response(json.dumps(payload, ensure_ascii=False, indent=2), media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@app.get("/api/export")
async def export_all(include_memory: bool = False) -> Response:
    """Все чаты с сообщениями и вложениями (и, по желанию, «Долгая память») одним JSON-файлом."""
    return _export_response(_export_payload(None, include_memory), selected=False)


@app.post("/api/export")
async def export_selected(body: ExportRequest) -> Response:
    """Только выбранные чаты: {"chat_ids": [...], "include_memory": false}. Без chat_ids — все."""
    return _export_response(_export_payload(body.chat_ids, body.include_memory), selected=body.chat_ids is not None)


@app.post("/api/import")
async def import_chats(body: ImportRequest) -> dict[str, Any]:
    """Восстанавливает чаты из экспорта. Каждый чат создаётся заново с новым id — существующие не затираются.
    Записи памяти добавляются, только если такой же записи ещё нет."""
    if body.format not in (None, EXPORT_FORMAT) or (not body.chats and not body.memory):
        raise HTTPException(422, "Это не архив DARK чата: нет чатов для импорта")
    presets = {p["name"]: p["id"] for p in db.list_presets()}
    preset_ids = set(presets.values())
    roles = {"user", "assistant", "system"}
    imported, messages_total = [], 0
    for c in body.chats:
        msgs = c.get("messages") if isinstance(c.get("messages"), list) else []
        msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") in roles and isinstance(m.get("content", ""), str)]
        for m in msgs:
            if not isinstance(m.get("attachments"), list):
                m["attachments"] = []
        # пресет ищем по имени (id в другой базе могут отличаться)
        pid = presets.get(c.get("preset_name")) or (c.get("preset_id") if c.get("preset_id") in preset_ids else None)
        chat = {**c, "preset_id": pid}
        if not auth.is_owner():  # друг/гость импортирует только себе
            chat.update(_owner_fields())
        new = db.import_chat(chat, msgs)
        imported.append({"id": new["id"], "title": new["title"]})
        messages_total += len(msgs)
    added_memory = skipped_memory = 0
    if body.memory and auth.is_owner():
        existing = {(m["category"], m["content"].strip()) for m in db.list_memory()}
        for m in body.memory:
            content = str(m.get("content") or "").strip() if isinstance(m, dict) else ""
            category = m.get("category") if isinstance(m, dict) and m.get("category") in CATEGORY_LABELS else "fact"
            if not content or (category, content) in existing:
                skipped_memory += 1
                continue
            try:
                priority = max(1, min(10, int(m.get("priority") or 5)))
            except (TypeError, ValueError):
                priority = 5
            db.create_memory(category, content, priority=priority,
                             pinned=bool(m.get("pinned")), is_active=m.get("is_active", True) is not False,
                             scope=m.get("scope") if m.get("scope") in db.MEMORY_SCOPES else "owner_only")
            existing.add((category, content))
            added_memory += 1
    return {"chats": imported, "imported_chats": len(imported), "imported_messages": messages_total,
            "imported_memory": added_memory, "skipped_memory": skipped_memory}


# ───────────────────────── веб-клиент и PWA ─────────────────────────
# На Windows MIME-типы берутся из реестра: .webmanifest там обычно нет, а .js бывает text/plain —
# тогда браузер не примет манифест и не зарегистрирует Service Worker. Задаём типы явно.
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/png", ".png")


@app.get("/sw.js", include_in_schema=False)
async def service_worker() -> FileResponse:
    # no-cache: браузер всегда сверяет sw.js с сервером, поэтому обновления оболочки доходят сразу
    return FileResponse(config.CLIENT_DIR / "sw.js", media_type="text/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest", include_in_schema=False)
async def web_manifest() -> FileResponse:
    return FileResponse(config.CLIENT_DIR / "manifest.webmanifest",
                        media_type="application/manifest+json; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})


# Монтируется последним, чтобы не перекрывать /api/*
class ShellStatic(StaticFiles):
    """Оболочка (HTML/JS/CSS) всегда сверяется с сервером (ETag → 304), иначе после обновления браузер
    может взять старый index.html из кэша вместе с новым app.js. Иконки кэшируются надолго."""

    async def get_response(self, path: str, scope: Any) -> Any:
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = ("public, max-age=604800" if path.replace("\\", "/").startswith("icons/")
                                         else "no-cache")
        return resp


app.mount("/", ShellStatic(directory=config.CLIENT_DIR, html=True), name="client")
