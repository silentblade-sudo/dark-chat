"""Конфигурация сервера. Все значения читаются из .env (или переменных окружения)."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "да"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


HOST: str = os.getenv("HOST", "127.0.0.1")
PORT: int = _int("PORT", 8000)
RELOAD: bool = _bool("RELOAD", False)

OLLAMA_URL: str = os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/")
DEFAULT_MODEL: str = os.getenv("DEFAULT_MODEL", "qwen2.5:3b")
NUM_CTX: int = _int("NUM_CTX", 6144)
REQUEST_TIMEOUT: float = _float("REQUEST_TIMEOUT", 600.0)
# Сколько ждать первого токена (загрузка модели + чтение длинного контекста на CPU), секунды
FIRST_TOKEN_TIMEOUT: float = _float("FIRST_TOKEN_TIMEOUT", 300.0)
# Сколько держать модель в ОЗУ после запроса (не выгружать при паузах)
KEEP_ALIVE: str = os.getenv("KEEP_ALIVE", "30m")
# Сколько токенов окна оставлять под ответ модели при обрезке истории
RESPONSE_RESERVE: int = _int("RESPONSE_RESERVE", 1024)

_db_path = Path(os.getenv("DB_PATH", "data/dark_chat.db"))
DB_PATH: Path = _db_path if _db_path.is_absolute() else BASE_DIR / _db_path

CORS_ORIGINS: list[str] = [
    o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()
] or ["*"]

HISTORY_LIMIT: int = _int("HISTORY_LIMIT", 40)  # устарело: история чата теперь целиком + сводка
# Сводка старых сообщений чата, которые не помещаются в окно NUM_CTX
SUMMARY_MAX_TOKENS: int = _int("SUMMARY_MAX_TOKENS", 600)
# После сжатия хвост чата занимает не больше этой доли бюджета — сжатие идёт редко, а не каждый ход
SUMMARY_KEEP_RATIO: float = _float("SUMMARY_KEEP_RATIO", 0.6)
MEMORY_LIMIT: int = _int("MEMORY_LIMIT", 30)
# Длина одной записи долгой памяти, символов. 1 000 000 — с запасом под лимит строки Firebase RTDB (10 МБ);
# SQLite длину TEXT не ограничивает. Больше не стоит: каждая запись целиком ходит в списке памяти.
MEMORY_MAX_CHARS: int = max(1000, _int("MEMORY_MAX_CHARS", 1_000_000))
# Сколько символов может прийти одним импортом в память (все записи вместе)
MEMORY_IMPORT_MAX_CHARS: int = _int("MEMORY_IMPORT_MAX_CHARS", 20_000_000)
# Какую долю окна модели может занять блок памяти в системном промпте (остальное — история, файлы, ответ).
# Длинные записи, не влезающие целиком, сокращаются (начало + конец); MEMORY_BUDGET_TOKENS>0 — жёсткий лимит.
MEMORY_BUDGET_SHARE: float = _float("MEMORY_BUDGET_SHARE", 0.25)
MEMORY_BUDGET_SHARE_SMALL: float = _float("MEMORY_BUDGET_SHARE_SMALL", 0.15)  # окно < 32k (локальная qwen)
MEMORY_BUDGET_TOKENS: int = _int("MEMORY_BUDGET_TOKENS", 0)
# Облачным моделям раньше уходил весь архив (до 25% окна в 1М токенов) — это и есть лишние секунды на каждый
# ответ. Теперь в промпт идут закреплённые + самые нужные к текущему вопросу (релевантность, приоритет),
# не больше MEMORY_PROMPT_LIMIT записей и MEMORY_PROMPT_MAX_CHARS символов всего. 0 — без этого предела.
MEMORY_PROMPT_LIMIT: int = _int("MEMORY_PROMPT_LIMIT", 40)
MEMORY_PROMPT_MAX_CHARS: int = _int("MEMORY_PROMPT_MAX_CHARS", 40_000)

# ── Google Gemini (облачный провайдер рядом с Ollama) ──
GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
def _models(name: str, default: str) -> list[str]:
    return list(dict.fromkeys(m.strip() for m in os.getenv(name, default).split(",") if m.strip()))


# Быстрые модели Gemini для обычного чата и лёгких задач (через запятую). Доступность зависит от ключа: см. README
GEMINI_MODELS: list[str] = _models("GEMINI_MODELS", "gemini-3.6-flash,gemini-3.1-flash-lite")
# Сильные модели для глубокого анализа и разбора: в селекторе отдельной группой, думают дольше (GEMINI_THINKING_DEEP).
# Пусто — группы нет. Модель, которой нет у ключа (404) или нет на бесплатном тарифе (лимит 0), сервер
# пропустит и честно сообщит, на какую переключился.
GEMINI_DEEP_MODELS: list[str] = [m for m in _models("GEMINI_DEEP_MODELS", "gemini-4-hydrogen,gemini-3.8-flash,gemma-4-31b-it")
                                 if m not in GEMINI_MODELS]
# Через какой адрес ходить в Gemini: свой шлюз/прокси, если Google не пускает из региона сервера.
# Пусто — напрямую. Ключи и пароли в коде не хранятся, только в .env / переменных Render.
GEMINI_PROXY: str = os.getenv("GEMINI_PROXY", "").strip()        # http(s)://… или socks5://…
GEMINI_BASE_URL: str = os.getenv("GEMINI_BASE_URL", "").strip()  # совместимый шлюз вместо generativelanguage
# Сколько токенов истории отдавать Gemini дословно. Окно модели ~1М; 200 000 — почти без обрезки и
# в пределах бесплатной квоты Google на входящие токены в минуту. Сводка включается только сверх этого.
GEMINI_CTX: int = _int("GEMINI_CTX", 200000)
# Лимит ответа Gemini (вместе с «размышлениями» модели)
GEMINI_MAX_OUTPUT: int = _int("GEMINI_MAX_OUTPUT", 8192)
# У моделей глубокого анализа размышления длинные — даём им больше места, чтобы ответ не обрезался
GEMINI_MAX_OUTPUT_DEEP: int = _int("GEMINI_MAX_OUTPUT_DEEP", 32768)
# Сколько ждать первого ответа Gemini, секунды (облаку не нужно столько, сколько CPU)
GEMINI_TIMEOUT: float = _float("GEMINI_TIMEOUT", 120.0)
# Сильные модели на глубоких размышлениях и под нагрузкой Google думают дольше
GEMINI_TIMEOUT_DEEP: float = _float("GEMINI_TIMEOUT_DEEP", 300.0)
# GEMINI_TIMEOUT / GEMINI_TIMEOUT_DEEP — таймаут ЧТЕНИЯ: сколько ждать следующую порцию данных (первый токен
# после размышлений или очередной кусок стрима). Длинный ответ, который идёт кусками, он не обрывает.
# Подключение к Google — отдельно и коротко:
GEMINI_CONNECT_TIMEOUT: float = _float("GEMINI_CONNECT_TIMEOUT", 20.0)
# Предохранитель на весь запрос целиком (секунды): длиннее этого Google ответ не готовит
GEMINI_TOTAL_TIMEOUT: float = _float("GEMINI_TOTAL_TIMEOUT", 1200.0)
# Повторы на транзитных сбоях (таймаут, обрыв, 408/500/502/504) до первого токена: сколько раз и базовая
# пауза (растёт вдвое: 1.5 → 3 → 6 с, с небольшим разбросом)
GEMINI_RETRIES: int = _int("GEMINI_RETRIES", 2)
# Переход на запасные модели. Лимит, 404, нет средств, фильтр — переход всегда (иначе ответа не будет вовсе).
# Таймаут — по умолчанию НЕТ: перебор 3–4 медленных моделей молча съедал 40–60 с; лучше честная ошибка и «Повторить».
ALLOW_FALLBACK_ON_TIMEOUT: bool = os.getenv("ALLOW_FALLBACK_ON_TIMEOUT", "0").strip().lower() in ("1", "true", "yes")
# Сколько запасных моделей пробовать за один ответ (0 — только выбранная, как переключатель в чате)
FALLBACK_MAX_MODELS: int = max(0, _int("FALLBACK_MAX_MODELS", 2))
GEMINI_RETRY_BACKOFF: float = _float("GEMINI_RETRY_BACKOFF", 1.5)
# Глубина «размышлений» Gemini перед ответом: MINIMAL / LOW / MEDIUM / HIGH.
# По умолчанию модель думает долго (~40 с даже на «привет») — для чата хватает LOW (~1–2 с)
GEMINI_THINKING: str = os.getenv("GEMINI_THINKING", "LOW").strip().upper()
# Для полного разбора конфликтной переписки — поглубже
GEMINI_THINKING_ANALYSIS: str = os.getenv("GEMINI_THINKING_ANALYSIS", "MEDIUM").strip().upper()
# Модели глубокого анализа (GEMINI_DEEP_MODELS) думают так и в чате, и в разборе — ради этого их и выбирают
GEMINI_THINKING_DEEP: str = os.getenv("GEMINI_THINKING_DEEP", "HIGH").strip().upper()

# ── Другие облачные провайдеры: OpenAI-совместимый API (DeepSeek, OpenRouter, OpenAI) ──
# Провайдер включается, когда задан его ключ. *_MODELS — быстрые модели, *_DEEP_MODELS — «Стратегия и глубокий
# анализ». Ключи — только в .env / переменных Render, в коде их нет.
DEEPSEEK_API_KEY: str = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE_URL: str = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip().rstrip("/")
DEEPSEEK_MODELS: list[str] = _models("DEEPSEEK_MODELS", "deepseek-flash")
DEEPSEEK_DEEP_MODELS: list[str] = _models("DEEPSEEK_DEEP_MODELS", "deepseek-v4-pro")
# OpenRouter — один ключ на сотни моделей: Claude, GPT, DeepSeek, Kimi, Qwen… (оплата с баланса OpenRouter)
OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_BASE_URL: str = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip().rstrip("/")
OPENROUTER_MODELS: list[str] = _models("OPENROUTER_MODELS", "")
OPENROUTER_DEEP_MODELS: list[str] = _models("OPENROUTER_DEEP_MODELS", "anthropic/claude-opus-5.5")
OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_BASE_URL: str = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
OPENAI_MODELS: list[str] = _models("OPENAI_MODELS", "")
OPENAI_DEEP_MODELS: list[str] = _models("OPENAI_DEEP_MODELS", "")
# Сколько токенов истории отдавать этим моделям (у них окно до 1М, но каждый токен — деньги)
COMPAT_CTX: int = _int("COMPAT_CTX", 200000)
COMPAT_MAX_OUTPUT: int = _int("COMPAT_MAX_OUTPUT", 8192)
COMPAT_MAX_OUTPUT_DEEP: int = _int("COMPAT_MAX_OUTPUT_DEEP", 32768)
# Глубина размышлений: off / low / medium / high / max (провайдер сам приводит к своей шкале)
COMPAT_REASONING: str = os.getenv("COMPAT_REASONING", "low").strip().lower()
COMPAT_REASONING_ANALYSIS: str = os.getenv("COMPAT_REASONING_ANALYSIS", "high").strip().lower()
COMPAT_REASONING_DEEP: str = os.getenv("COMPAT_REASONING_DEEP", "high").strip().lower()
COMPAT_REASONING_DEEP_ANALYSIS: str = os.getenv("COMPAT_REASONING_DEEP_ANALYSIS", "max").strip().lower()
# Прокси для этих провайдеров (по умолчанию тот же, что у Gemini)
CLOUD_PROXY: str = os.getenv("CLOUD_PROXY", "").strip() or GEMINI_PROXY
# Модель глубокого анализа недоступна (баланс, лимит, 404) — пробовать сильные модели других провайдеров
CROSS_PROVIDER_FALLBACK: bool = os.getenv("CROSS_PROVIDER_FALLBACK", "1").strip().lower() not in ("0", "false", "no", "")
# Фильтры безопасности Gemini: OFF / BLOCK_NONE / BLOCK_ONLY_HIGH / BLOCK_MEDIUM_AND_ABOVE.
# OFF — разбор чужих оскорблений и логов не обрывается ложными срабатываниями
GEMINI_SAFETY: str = os.getenv("GEMINI_SAFETY", "OFF").strip().upper()

# ── Облако (Render / Railway) ──
# CLOUD_MODE=1: локальной Ollama нет — сервер её не опрашивает, в интерфейсе только модели Gemini
CLOUD_MODE: bool = _bool("CLOUD_MODE", False)
# Код доступа: если задан, все /api/... требуют заголовок X-Access-Code. Пусто — вход свободный
ACCESS_CODE: str = os.getenv("ACCESS_CODE", "").strip()
# ACCESS_CODE — код Командира (владельца). Коды друзей и гостей создаются в интерфейсе («Доступ и коды»).
OWNER_NAME: str = os.getenv("OWNER_NAME", "Silent Blade").strip() or "Silent Blade"
# Подтверждённые «свои» по умолчанию (через запятую): профили создаются при старте, если их ещё нет.
# Имя само по себе прав не даёт — «свой» входит именным кодом или одноразовым кодом из Telegram.
TRUSTED_NAMES: list[str] = [n.strip() for n in os.getenv("TRUSTED_NAMES", "").split(",") if n.strip()]
# Минимум о Командире, который DARK может рассказывать «своим» (остальное о нём закрыто). Можно дополнять
# записями памяти категории «Минимум о Командире» с видимостью «Свои».
OWNER_BRIEF: str = os.getenv("OWNER_BRIEF", "").strip()

# ── Вход с разных устройств: одноразовый код в Telegram ──
# Бот: @BotFather → /newbot → токен. Командир и «свои» один раз пишут боту /start, Командир привязывает их чаты.
TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
OWNER_TELEGRAM_CHAT_ID: str = os.getenv("OWNER_TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_API_BASE: str = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").strip().rstrip("/")
TELEGRAM_PROXY: str = os.getenv("TELEGRAM_PROXY", "").strip()
OTP_TTL: int = _int("OTP_TTL", 300)               # сколько живёт код, секунды
OTP_MAX_ATTEMPTS: int = _int("OTP_MAX_ATTEMPTS", 5)  # неверных вводов — и код сгорает
OTP_RESEND_SECONDS: int = _int("OTP_RESEND_SECONDS", 60)
# Общее кодовое слово «своих»: без него «свой» не получит код. Хранится только на сервере, наружу не отдаётся.
# Пусто — вход «своих» закрыт (Командир входит как обычно).
TRUSTED_CODEWORD: str = os.getenv("TRUSTED_CODEWORD", "").strip()
# 1 — код «своего» начинает работать только после «✅ Одобрить» Командира в Telegram; 0 — сразу, «Отклонить» сжигает
TRUSTED_LOGIN_APPROVAL: bool = _bool("TRUSTED_LOGIN_APPROVAL", True)
# Как бот получает нажатия кнопок: webhook (адрес сервиса; на Render берётся RENDER_EXTERNAL_URL) или опрос
TELEGRAM_WEBHOOK_BASE: str = (os.getenv("TELEGRAM_WEBHOOK_BASE", "").strip()
                              or os.getenv("RENDER_EXTERNAL_URL", "").strip()).rstrip("/")
TELEGRAM_POLLING: bool = _bool("TELEGRAM_POLLING", True)
# Часовой пояс времени в уведомлениях (например Europe/Moscow); пусто — UTC
NOTIFY_TZ: str = os.getenv("NOTIFY_TZ", "").strip()
SESSION_DAYS: int = _int("SESSION_DAYS", 30)       # сколько живёт вход устройства
# Защита от перебора: столько неверных кодов с одного IP — и блокировка на AUTH_LOCK_SECONDS
AUTH_MAX_FAILS: int = max(1, int(os.getenv("AUTH_MAX_FAILS", "5") or 5))
AUTH_LOCK_SECONDS: int = max(60, int(os.getenv("AUTH_LOCK_SECONDS", "600") or 600))
# Откуда брать IP клиента для блокировки. По умолчанию на Render (переменная RENDER) — заголовки Cloudflare,
# иначе адрес соединения. Свой прокси: CLIENT_IP_HEADER=x-real-ip (заголовок, который прокси ПЕРЕЗАПИСЫВАЕТ).
_ip_hdr = os.getenv("CLIENT_IP_HEADER", "").strip().lower()
CLIENT_IP_HEADERS: list[str] = ([h.strip() for h in _ip_hdr.split(",") if h.strip()] if _ip_hdr and _ip_hdr != "none"
                                else [] if _ip_hdr == "none"
                                else ["true-client-ip", "cf-connecting-ip"] if os.getenv("RENDER") else [])
# Другие имена/прозвища Командира через запятую (только в .env): гостю они не показываются,
# а сервер по ним замечает, что гость говорит о создателе
OWNER_ALIASES: list[str] = [a.strip() for a in os.getenv("OWNER_ALIASES", "").split(",") if a.strip()]

# ── Нейросетевая озвучка edge-tts (работает и на Linux-сервере, без Windows SAPI) ──
# Единственный пресет «Ласковый аниме-голос». Базовый голос — мультиязычный женский: он читает русский
# (японский ja-JP-NanamiNeural кириллицу не произносит — сервис не отдаёт звук).
TTS_VOICE: str = os.getenv("TTS_VOICE", "en-US-AvaMultilingualNeural").strip()
TTS_PITCH: str = os.getenv("TTS_PITCH", "+22Hz").strip()
TTS_RATE: str = os.getenv("TTS_RATE", "+4%").strip()

# ── Firebase Realtime Database (облачное хранилище чатов, памяти и пресетов) ──
# Пусто — данные в локальном SQLite (DB_PATH). Пример: https://dark-chat-default-rtdb.europe-west1.firebasedatabase.app
FIREBASE_DB_URL: str = os.getenv("FIREBASE_DB_URL", "").strip().rstrip("/")
# JSON-ключ сервисного аккаунта одной строкой (опционально; иначе GOOGLE_APPLICATION_CREDENTIALS или без токена)
FIREBASE_SERVICE_ACCOUNT_JSON: str = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
FIREBASE_TIMEOUT: float = _float("FIREBASE_TIMEOUT", 15.0)

# ── Прикреплённые файлы ──
ATTACH_MAX_FILES: int = int(os.getenv("ATTACH_MAX_FILES", "10"))
ATTACH_MAX_CHARS: int = int(os.getenv("ATTACH_MAX_CHARS", "1000000"))           # один файл, сохраняется в БД
ATTACH_MAX_TOTAL_CHARS: int = int(os.getenv("ATTACH_MAX_TOTAL_CHARS", "2000000"))  # все файлы сообщения
# Фото и скриншоты (PNG/JPG/WEBP/GIF): хранятся рядом с сообщением, Gemini получает их как картинки
ATTACH_IMAGE_MAX_BYTES: int = int(os.getenv("ATTACH_IMAGE_MAX_BYTES", str(5 * 1024 * 1024)))   # одна картинка
ATTACH_IMAGE_MAX_TOTAL: int = int(os.getenv("ATTACH_IMAGE_MAX_TOTAL", str(16 * 1024 * 1024)))  # все в сообщении
IMAGES_IN_CONTEXT: int = int(os.getenv("IMAGES_IN_CONTEXT", "6"))  # сколько последних картинок чата видит модель
# Файлы получают всё окно модели, кроме места под системный промпт и ответ (ATTACH_PROMPT_RESERVE + RESPONSE_RESERVE).
# Урезаются только если не влезают в окно самой модели — иначе Ollama молча отрезала бы начало промпта.
ATTACH_CONTEXT_SHARE: float = float(os.getenv("ATTACH_CONTEXT_SHARE", "1.0"))
ATTACH_PROMPT_RESERVE: int = int(os.getenv("ATTACH_PROMPT_RESERVE", "2600"))
CLIENT_DIR: Path = BASE_DIR / "client"
