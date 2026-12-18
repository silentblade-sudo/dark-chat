"""Провайдеры моделей: локальная Ollama, Google Gemini (SDK google-genai) и OpenAI-совместимые
облачные провайдеры (DeepSeek, OpenRouter, OpenAI) — через httpx.

Единый интерфейс для main.py:
- stream_chat(...)  — потоковый ответ; отдаёт события ("token", str) / ("done", stats) / ("error", str);
- complete(...)     — разовый короткий запрос (классификатор переписки, сводка начала чата);
- context_window()  — сколько токенов истории можно отдать модели.
Gemini определяется по имени («gemini…»), модели других провайдеров — по спискам *_MODELS в .env,
всё остальное — локальная Ollama.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import json
import logging
import random
import re
import time
from typing import Any, AsyncIterator, Optional

import httpx

from . import config

log = logging.getLogger("dark_chat.llm")

try:  # SDK необязателен: без него остаются только локальные модели
    from google import genai
    from google.genai import errors as genai_errors
    from google.genai import types as genai_types
except ImportError:  # pragma: no cover
    genai = None  # type: ignore[assignment]
    genai_errors = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]

Event = tuple[str, Any]


def is_gemini(model: str) -> bool:
    """Модель Google AI Studio: «gemini…» или явно перечисленная в GEMINI_*MODELS (например, gemma-4-31b-it)."""
    name = (model or "").strip()
    return name.lower().startswith("gemini") or name in config.GEMINI_MODELS or name in config.GEMINI_DEEP_MODELS


def gemini_enabled() -> bool:
    return bool(config.GEMINI_API_KEY) and genai is not None


class Provider:
    """OpenAI-совместимый облачный провайдер: DeepSeek, OpenRouter, OpenAI."""

    def __init__(self, pid: str, label: str, key: str, base_url: str, fast: list[str], deep: list[str]):
        self.id, self.label, self.key, self.base_url = pid, label, key, base_url
        self.deep = list(dict.fromkeys(deep))
        self.fast = [m for m in dict.fromkeys(fast) if m not in self.deep]

    @property
    def models(self) -> list[str]:
        return self.deep + self.fast


def compat_providers() -> list[Provider]:
    """Включённые провайдеры (есть ключ и хотя бы одна модель), в порядке приоритета для фоллбэка."""
    out = []
    for pid, label, key, url, fast, deep in (
        ("deepseek", "DeepSeek", config.DEEPSEEK_API_KEY, config.DEEPSEEK_BASE_URL,
         config.DEEPSEEK_MODELS, config.DEEPSEEK_DEEP_MODELS),
        ("openrouter", "OpenRouter", config.OPENROUTER_API_KEY, config.OPENROUTER_BASE_URL,
         config.OPENROUTER_MODELS, config.OPENROUTER_DEEP_MODELS),
        ("openai", "OpenAI", config.OPENAI_API_KEY, config.OPENAI_BASE_URL,
         config.OPENAI_MODELS, config.OPENAI_DEEP_MODELS),
    ):
        p = Provider(pid, label, key, url, fast, deep)
        if key and p.models:
            out.append(p)
    return out


def compat_provider(model: str) -> Optional[Provider]:
    if is_gemini(model):
        return None
    return next((p for p in compat_providers() if model in p.models), None)


def is_cloud(model: str) -> bool:
    """Облачная модель (Gemini или OpenAI-совместимый провайдер), а не локальная Ollama."""
    return is_gemini(model) or compat_provider(model) is not None


def provider_of(model: str) -> str:
    if is_gemini(model):
        return "gemini"
    p = compat_provider(model)
    return p.id if p else "ollama"


PROVIDER_LABELS = {"gemini": "Gemini", "deepseek": "DeepSeek", "openrouter": "OpenRouter",
                   "openai": "OpenAI", "ollama": "Ollama"}


def provider_label(model: str) -> str:
    return PROVIDER_LABELS.get(provider_of(model), "Модель")


def context_window(model: str) -> int:
    """Окно, под которое режется история. У облачных моделей оно огромное, но держим разумный предел."""
    if is_gemini(model):
        return config.GEMINI_CTX
    return config.COMPAT_CTX if compat_provider(model) else config.NUM_CTX


def ollama_enabled() -> bool:
    """В облачном режиме локальной Ollama нет — сервер её даже не опрашивает."""
    return not config.CLOUD_MODE


def all_gemini_models() -> list[str]:
    return list(dict.fromkeys(config.GEMINI_DEEP_MODELS + config.GEMINI_MODELS))


def gemini_tier(model: str) -> str:
    """deep — модели глубокого анализа (GEMINI_DEEP_MODELS), fast — быстрые (GEMINI_MODELS и прочие)."""
    return "deep" if model in config.GEMINI_DEEP_MODELS else "fast"


def model_tier(model: str) -> str:
    """deep — «Стратегия и глубокий анализ» (любой провайдер), fast — быстрые."""
    if is_gemini(model):
        return gemini_tier(model)
    p = compat_provider(model)
    return "deep" if p and model in p.deep else "fast"


def first_token_timeout(model: str) -> float:
    return config.GEMINI_TIMEOUT_DEEP if model_tier(model) == "deep" else config.GEMINI_TIMEOUT


def thinking_for(model: str, analysis: bool = False) -> str:
    if gemini_tier(model) == "deep":
        return config.GEMINI_THINKING_DEEP
    return config.GEMINI_THINKING_ANALYSIS if analysis else config.GEMINI_THINKING


def cloud_models() -> list[dict[str, Any]]:
    """Все облачные модели для селектора: провайдер, уровень, умеет ли смотреть картинки, недоступность."""
    out: list[dict[str, Any]] = []
    groups: list[tuple[str, list[str], list[str]]] = []
    if gemini_enabled():
        groups.append(("gemini", config.GEMINI_DEEP_MODELS, config.GEMINI_MODELS))
    groups += [(p.id, p.deep, p.fast) for p in compat_providers()]
    for pid, deep, fast in groups:
        for name in list(dict.fromkeys(deep + fast)):
            if any(m["name"] == name for m in out):
                continue
            out.append({"name": name, "provider": pid, "provider_label": PROVIDER_LABELS[pid],
                        "size": None, "family": pid, "parameter_size": None,
                        "tier": "deep" if name in deep else "fast", "vision": supports_images(name),
                        "unavailable": unavailable_reason(name)})
    return out


def default_model() -> str:
    """Модель по умолчанию: в облаке DEFAULT_MODEL из Ollama бессмысленна — берём первую облачную быструю."""
    if config.CLOUD_MODE and not is_cloud(config.DEFAULT_MODEL):
        if gemini_enabled() and all_gemini_models():
            return (config.GEMINI_MODELS or all_gemini_models())[0]
        for p in compat_providers():
            return (p.fast or p.deep)[0]
    return config.DEFAULT_MODEL


# ───────────── дневные лимиты Gemini и фоллбэк между моделями ─────────────
# Google обнуляет дневные квоты бесплатного ключа в полночь по тихоокеанскому времени (~08:00 UTC).
# Модель, упёршуюся в дневной лимит, до сброса пропускаем — не тратим на неё лишний запрос.
_exhausted_until: dict[str, tuple[float, str]] = {}


def _next_quota_reset() -> float:
    now = time.time()
    day = 86400
    reset = (now // day) * day + 8 * 3600  # сегодня 08:00 UTC
    return reset if reset > now else reset + day


def _mark_exhausted(model: str, why: str = "дневной лимит исчерпан", seconds: Optional[float] = None) -> None:
    until = time.time() + seconds if seconds else _next_quota_reset()
    _exhausted_until[model] = (until, why)
    log.warning("%s: «%s» — %s, модель пропускается до %s UTC", provider_label(model), model, why,
                time.strftime("%H:%M", time.gmtime(until)))


def _is_exhausted(model: str) -> bool:
    return unavailable_reason(model) is not None


def unavailable_reason(model: str) -> Optional[str]:
    """Почему модель сейчас пропускается (лимит, нет доступа, нет средств) — или None."""
    entry = _exhausted_until.get(model)
    if entry and entry[0] > time.time():
        return entry[1]
    _exhausted_until.pop(model, None)
    return None


def cloud_candidates(model: str) -> list[str]:
    """Порядок попыток: выбранная модель → тот же провайдер и уровень → (для глубокого анализа) сильные модели
    других провайдеров → быстрые модели того же провайдера. Недоступные сейчас — в конец."""
    tier = model_tier(model)
    pid = provider_of(model)

    def models_of(provider: str, t: str) -> list[str]:
        if provider == "gemini":
            if not gemini_enabled():
                return []
            return config.GEMINI_DEEP_MODELS if t == "deep" else config.GEMINI_MODELS
        p = next((x for x in compat_providers() if x.id == provider), None)
        return (p.deep if t == "deep" else p.fast) if p else []

    others = (["gemini"] if gemini_enabled() else []) + [p.id for p in compat_providers()]
    ordered = [model] + models_of(pid, tier)
    if tier == "deep" and config.CROSS_PROVIDER_FALLBACK:
        for other in others:
            if other != pid:
                ordered += models_of(other, "deep")
    ordered += models_of(pid, "fast" if tier == "deep" else "deep")
    ordered = list(dict.fromkeys(ordered))
    fresh = [m for m in ordered if not _is_exhausted(m)]
    return fresh + [m for m in ordered if m not in fresh]


def gemini_candidates(model: str) -> list[str]:
    """Только модели Gemini (для служебных запросов): выбранная, тот же уровень, остальные."""
    same = config.GEMINI_DEEP_MODELS if gemini_tier(model) == "deep" else config.GEMINI_MODELS
    other = config.GEMINI_MODELS if gemini_tier(model) == "deep" else config.GEMINI_DEEP_MODELS
    ordered = list(dict.fromkeys([model] + same + other))
    fresh = [m for m in ordered if not _is_exhausted(m)]
    return fresh + [m for m in ordered if m not in fresh]


REGION_MARKERS = ("location is not supported", "user location", "not available in your country",
                  "unsupported_country", "region", "country")


def _quota_kind(e: BaseException) -> Optional[str]:
    """Почему модель не ответила и стоит ли пробовать следующую:
    day — дневной лимит; plan — модели нет на бесплатном тарифе (лимит 0); minute — поминутный 429;
    busy — 503 перегрузка; missing — 404, модель недоступна ключу. None — ошибка общая (ключ, регион…),
    следующая модель её не исправит."""
    if genai_errors is None or not isinstance(e, genai_errors.APIError):
        return None
    msg = str(e.message or "").lower()
    if any(m in msg for m in REGION_MARKERS) and e.code in (400, 403):
        return None
    if e.code == 429:
        if re.search(r"limit:\s*0\b", msg):
            return "plan"
        return "day" if "perday" in msg.replace(" ", "") else "minute"
    if e.code == 503 or (e.status or "") == "UNAVAILABLE":
        return "busy"
    if e.code == 404 or "no longer available" in msg:
        return "missing"
    return None


# Причины переключения — раздельно: 503 (перегрузка у провайдера) ≠ 429 (наш лимит запросов, RPM/RPD)
SWITCH_REASON = {"day": "дневной лимит запросов исчерпан (RPD)", "plan": "нет доступа на бесплатном тарифе ключа",
                 "minute": "лимит запросов в минуту (RPM)", "busy": "перегрузка у провайдера",
                 "missing": "модель недоступна этому ключу", "balance": "на счёте провайдера нет средств",
                 "blocked": "сработал фильтр безопасности", "timeout": "не ответила вовремя (таймаут)"}
# код причины — в журнал, метаданные и текст ошибки
REASON_CODE = {"day": "429 RPD", "plan": "429 лимит 0", "minute": "429 RPM", "busy": "503",
               "missing": "404", "balance": "402", "blocked": "фильтр", "timeout": "таймаут"}
QUOTA_KINDS = {"day", "plan", "minute"}  # 429: упёрлись в собственную квоту
# какие причины запоминаем, чтобы не тратить запрос на заведомо недоступную модель (секунды; None — до сброса квот)
# minute: на время, которое назвал Google («retry in 37s»), иначе на минуту — без мгновенного добива той же квоты
SKIP_FOR = {"day": None, "plan": None, "missing": None, "balance": 3600.0, "minute": 60.0}


def retry_after(e: BaseException) -> Optional[float]:
    """Через сколько секунд Google разрешает повтор после 429 (RetryInfo.retryDelay или «retry in 37.2s»)."""
    for raw in (str(getattr(e, "details", "") or ""), str(getattr(e, "message", "") or ""), str(e)):
        m = re.search(r"retry(?:Delay)?['\"]?\s*(?:in|:)\s*['\"]?(\d+(?:\.\d+)?)\s*s", raw, re.I)
        if m:
            return min(3600.0, max(1.0, float(m.group(1))))
    return None


def reason_label(kind: str) -> str:
    code = REASON_CODE.get(kind)
    return f"{SWITCH_REASON.get(kind, kind)}{f' [{code}]' if code else ''}"


# ───────────────────────── Gemini ─────────────────────────

_client: Any = None

# Таймаут чтения текущего запроса: у быстрых моделей короче, у «Стратега» (deep) длиннее.
# Ставится в _gemini_attempt и читается транспортом — запросы идут в той же задаче asyncio.
_READ_TIMEOUT: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar("gemini_read_timeout", default=None)


class _SplitTimeouts(httpx.AsyncBaseTransport):
    """Раздельные таймауты для запросов SDK к Gemini.

    SDK google-genai сам умеет только один таймаут. Если установлен aiohttp, этот таймаут становится
    ClientTimeout(total=…) на ВЕСЬ стрим: длинный ответ «Стратега» обрывался голым TimeoutError
    («Gemini: непредвиденная ошибка (TimeoutError: )»). Здесь же:
      connect — установить соединение (GEMINI_CONNECT_TIMEOUT);
      read    — ждать следующую порцию данных: первый токен после размышлений или очередной кусок стрима
                (GEMINI_TIMEOUT / GEMINI_TIMEOUT_DEEP). Общей длительности ответа он не ограничивает."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    @staticmethod
    def timeouts() -> dict[str, float]:
        read = _READ_TIMEOUT.get() or config.GEMINI_TIMEOUT
        return {"connect": config.GEMINI_CONNECT_TIMEOUT, "read": read,
                "write": max(60.0, config.GEMINI_CONNECT_TIMEOUT), "pool": config.GEMINI_CONNECT_TIMEOUT}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.extensions["timeout"] = self.timeouts()
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _gemini_http() -> httpx.AsyncClient:
    """httpx-клиент для SDK: заодно уводит SDK с aiohttp, где таймаут — на весь ответ целиком."""
    inner = httpx.AsyncHTTPTransport(proxy=config.GEMINI_PROXY or None, retries=0)
    return httpx.AsyncClient(transport=_SplitTimeouts(inner))


def _gemini_client() -> Any:
    global _client
    if _client is None:
        _client = genai.Client(
            api_key=config.GEMINI_API_KEY,
            http_options=genai_types.HttpOptions(
                # верхняя граница всего запроса (сообщается и серверу Google); фактические таймауты —
                # раздельные, их ставит _SplitTimeouts
                timeout=int(config.GEMINI_TOTAL_TIMEOUT * 1000),
                # повторы SDK выключены: транзитные сбои (таймаут, 502/504) повторяет _gemini_attempt с паузой,
                # а 429 на бесплатном ключе — обычно дневной лимит, повтор его только жжёт
                retry_options=genai_types.HttpRetryOptions(attempts=1),
                httpx_async_client=_gemini_http(),
                # регион сервера не пускают к Google — можно ходить через свой прокси или шлюз
                **({"base_url": config.GEMINI_BASE_URL} if config.GEMINI_BASE_URL else {}),
                **({"client_args": {"proxy": config.GEMINI_PROXY}} if config.GEMINI_PROXY else {}),
            ),
        )
    return _client


TRANSIENT_CODES = {408, 500, 502, 504}


def is_transient(e: BaseException) -> bool:
    """Сбой, который обычно проходит сам: таймаут, обрыв соединения, 408/500/502/504 от шлюза Google.
    Такой запрос стоит повторить с паузой. 429/503/404 и ошибки ключа сюда не входят — их решает фоллбэк."""
    if isinstance(e, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException,
                      httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)):
        return True
    if isinstance(e, httpx.ConnectError):
        return True
    if genai_errors is not None and isinstance(e, genai_errors.APIError):
        return e.code in TRANSIENT_CODES
    return False


def is_timeout(e: BaseException) -> bool:
    if isinstance(e, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        return True
    return genai_errors is not None and isinstance(e, genai_errors.APIError) and e.code in (408, 504)


def retry_delay(n: int) -> float:
    """Пауза перед повтором n (0, 1, …): экспонента от GEMINI_RETRY_BACKOFF плюс небольшой разброс."""
    base = config.GEMINI_RETRY_BACKOFF * (2 ** n)
    return base + random.uniform(0, base * 0.25) if base > 0 else 0.0


_VISION_RE = re.compile(r"^(anthropic/|google/|openai/gpt-|x-ai/grok|gpt-|deepseek-flash$)", re.I)


def supports_images(model: str) -> bool:
    """Картинки видят Gemini и мультимодальные облачные модели (Claude, GPT, deepseek-flash);
    локальные модели Ollama (qwen) — нет."""
    if is_gemini(model):
        return True
    return compat_provider(model) is not None and bool(_VISION_RE.search(model))


def _gemini_contents(history: list[dict[str, Any]]) -> list[Any]:
    contents = []
    for m in history:
        role = "model" if m["role"] == "assistant" else "user"
        parts = []
        for img in m.get("images") or []:  # фото и скриншоты — отдельными частями с mimeType
            parts.append(genai_types.Part.from_bytes(data=base64.b64decode(img["data"]), mime_type=img["mime"]))
        parts.append(genai_types.Part(text=m["content"]))
        contents.append(genai_types.Content(role=role, parts=parts))
    return contents


def _gemini_config(system: str, *, temperature: Optional[float], top_p: Optional[float],
                   max_tokens: int, stop: Optional[list[str]] = None, thinking: Optional[str] = None) -> Any:
    kwargs: dict[str, Any] = {
        "system_instruction": system,
        # у Gemini в лимит входят и токены «размышлений» модели — оставляем им запас
        "max_output_tokens": max_tokens,
        "safety_settings": [
            genai_types.SafetySetting(category=c, threshold=config.GEMINI_SAFETY or "OFF")
            for c in ("HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
                      "HARM_CATEGORY_DANGEROUS_CONTENT", "HARM_CATEGORY_SEXUALLY_EXPLICIT")
        ],
    }
    if temperature is not None:
        kwargs["temperature"] = temperature
    if top_p is not None:
        kwargs["top_p"] = top_p
    if stop:
        kwargs["stop_sequences"] = stop[:5]
    if thinking:
        kwargs["thinking_config"] = genai_types.ThinkingConfig(thinking_level=thinking)
    return genai_types.GenerateContentConfig(**kwargs)


def gemini_error_text(e: BaseException, model: str) -> str:
    """Понятное сообщение для чата вместо сырого исключения SDK."""
    if genai_errors is not None and isinstance(e, genai_errors.APIError):
        code, status, msg = e.code, (e.status or ""), str(e.message or "")
        low = msg.lower()
        if "api key" in low or "api_key" in low or status == "UNAUTHENTICATED" or code == 401:
            return "Gemini: ключ GEMINI_API_KEY не принят Google. Проверь ключ в .env и перезапусти сервер."
        if any(m in low for m in REGION_MARKERS):
            where = ("регион, где запущен сервер (Render)" if config.CLOUD_MODE else "твой регион / IP")
            fix = ("Смени регион сервиса на Render (Frankfurt / Oregon) или задай GEMINI_PROXY." if config.CLOUD_MODE
                   else "Включи VPN, задай GEMINI_PROXY в .env или выбери локальную модель Ollama.")
            return f"Gemini: Google не пускает запросы через {where}. {fix}"
        if code == 429 and re.search(r"limit:\s*0\b", low):
            return (f"Gemini: «{model}» недоступна на бесплатном тарифе ключа (лимит 0). "
                    "Выбери другую модель или подключи оплату в Google AI Studio.")
        if code == 429:
            if "per day" in low or "perday" in low.replace(" ", ""):
                limit = re.search(r"limit:\s*(\d+)", msg)
                per = f" ({limit.group(1)} запросов в сутки)" if limit else ""
                return (f"Gemini: дневной лимит бесплатного ключа для «{model}» исчерпан{per}. "
                        "Он обновится завтра — пока выбери другую модель Gemini или локальную Ollama.")
            return (f"Gemini: слишком много запросов к «{model}» за минуту. "
                    "Подожди минуту или переключись на другую модель / локальную Ollama.")
        if code == 503 or status == "UNAVAILABLE":
            return f"Gemini: модель «{model}» сейчас перегружена у Google. Попробуй позже или выбери другую."
        if code == 404 or "no longer available" in low:
            return (f"Gemini: модель «{model}» недоступна для твоего ключа (или снята Google). "
                    "Выбери другую в списке или поправь GEMINI_MODELS / GEMINI_DEEP_MODELS.")
        if code == 403:
            return "Gemini: доступ запрещён (403). Проверь, что для ключа включён Gemini API."
        if code in (408, 504):
            return (f"Gemini: Google не успел подготовить ответ «{model}» ({code}, таймаут шлюза). "
                    "Нажми «Повторить» или выбери более быструю модель.")
        if code and code >= 500:
            return f"Gemini: ошибка на стороне Google ({code}). Попробуй ещё раз чуть позже."
        return f"Gemini: ошибка {code} {status}: {msg[:200]}"
    if isinstance(e, httpx.ConnectTimeout):
        return (f"Gemini: не удалось подключиться к Google за {int(config.GEMINI_CONNECT_TIMEOUT)} с — "
                "сеть или прокси не отвечают. Нажми «Повторить» чуть позже или выбери локальную модель.")
    if isinstance(e, httpx.ConnectError):
        return "Нет связи с Google Gemini — проверь интернет. Локальные модели Ollama работают офлайн."
    if isinstance(e, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        return (f"Gemini: «{model}» не прислала данных за {int(first_token_timeout(model))} с (таймаут ожидания "
                "ответа). Нажми «Повторить» или выбери более быструю модель.")
    if isinstance(e, httpx.HTTPError):
        return f"Сетевая ошибка при запросе к Gemini: {e}"
    return f"Gemini: непредвиденная ошибка ({type(e).__name__}: {e})"


def _blocked_reason(chunk: Any) -> Optional[str]:
    fb = getattr(chunk, "prompt_feedback", None)
    if fb is not None and getattr(fb, "block_reason", None):
        return str(fb.block_reason)
    for c in getattr(chunk, "candidates", None) or []:
        reason = str(getattr(c, "finish_reason", "") or "")
        if any(r in reason for r in ("SAFETY", "PROHIBITED", "BLOCKLIST", "SPII")):
            return reason
    return None


async def _gemini_attempt(model: str, system: str, contents: list[Any], temperature: Optional[float],
                          top_p: Optional[float], options: dict[str, Any]) -> AsyncIterator[Event]:
    """Одна модель Gemini: ("token", str)… затем ("done", stats) или ("fail", {kind, text}).
    Транзитный сбой (таймаут, обрыв, 502/504) до первого токена — повтор той же модели с паузой
    (GEMINI_RETRIES раз), о каждом повторе — событие ("status", текст)."""
    no_thinking = False
    retries = 0
    _READ_TIMEOUT.set(first_token_timeout(model))
    while True:
        # глубина размышлений — под конкретную модель: сильные думают на GEMINI_THINKING_DEEP
        thinking = None if no_thinking else thinking_for(model, options.get("analysis", False))
        max_tokens = int(options.get("max_output_tokens") or (
            config.GEMINI_MAX_OUTPUT_DEEP if gemini_tier(model) == "deep" else config.GEMINI_MAX_OUTPUT))
        cfg = _gemini_config(system, temperature=temperature, top_p=top_p, max_tokens=max_tokens,
                             stop=options.get("stop"), thinking=thinking)
        usage: Any = None
        got_text = False
        blocked: Optional[str] = None
        finish = ""
        try:
            stream = await _gemini_client().aio.models.generate_content_stream(
                model=model, contents=contents, config=cfg)
            async for chunk in stream:
                usage = getattr(chunk, "usage_metadata", None) or usage
                blocked = blocked or _blocked_reason(chunk)
                text = ""
                for c in getattr(chunk, "candidates", None) or []:
                    finish = str(getattr(c, "finish_reason", "") or "") or finish
                    for p in (getattr(getattr(c, "content", None), "parts", None) or []):
                        if getattr(p, "text", None) and not getattr(p, "thought", False):
                            text += p.text
                if text:
                    got_text = True
                    yield ("token", text)
        except Exception as e:  # noqa: BLE001 — всё превращаем в понятную ошибку для чата
            log.warning("Gemini (%s): %s [%s]", model, gemini_error_text(e, model), type(e).__name__)
            # модель не понимает заданную глубину размышлений — та же модель ещё раз, без неё
            if (not got_text and thinking and not no_thinking
                    and getattr(e, "code", None) == 400 and "thinking" in str(getattr(e, "message", "")).lower()):
                no_thinking = True
                continue
            # таймаут / обрыв / 502 / 504 до первого токена — повторяем ту же модель с паузой
            if not got_text and is_transient(e) and retries < config.GEMINI_RETRIES:
                delay = retry_delay(retries)
                retries += 1
                what = "не ответила вовремя" if is_timeout(e) else "сбой связи"
                log.info("Gemini (%s): %s — повтор %d/%d через %.1f с",
                         model, what, retries, config.GEMINI_RETRIES, delay)
                yield ("status", f"Gemini «{model}»: {what} — повтор {retries}/{config.GEMINI_RETRIES}…")
                await asyncio.sleep(delay)
                continue
            if got_text:
                text = gemini_error_text(e, model)
                if is_transient(e):
                    text = "Ответ оборвался посреди текста: " + text[0].lower() + text[1:]
                yield ("fail", {"kind": None, "text": text})
                return
            kind = _quota_kind(e) or ("timeout" if is_timeout(e) else None)
            text = gemini_error_text(e, model)
            if retries:
                text += f" Попыток: {retries + 1}."
            yield ("fail", {"kind": kind, "text": text, "retry_after": retry_after(e) if kind == "minute" else None})
            return
        if not got_text:
            if blocked:
                yield ("fail", {"kind": "blocked", "text": f"Gemini отказался отвечать: сработал фильтр безопасности "
                                                          f"({blocked}). Переформулируй или выбери другую модель."})
            else:
                yield ("fail", {"kind": None, "text": "Gemini вернул пустой ответ. Попробуй ещё раз или выбери "
                                                      "другую модель."})
            return
        tail = _cut_note(blocked=bool(blocked), length="MAX_TOKENS" in finish)
        if tail:
            yield ("token", tail)
        out = int(getattr(usage, "candidates_token_count", 0) or 0)
        yield ("done", {
            "eval_count": out or None,
            # облако присылает текст крупными кусками — «ток/с» по ним бессмысленны, показываем время ответа
            "eval_duration": None,
            "prompt_eval_count": getattr(usage, "prompt_token_count", None),
            "provider": "gemini",
            "model": model,
        })
        return


def _cut_note(*, blocked: bool, length: bool) -> str:
    """Пометка в конце ответа, если он оборвался не сам по себе — чтобы обрыв не выглядел как конец мысли."""
    if blocked:
        return "\n\n_(ответ оборван фильтром безопасности провайдера — продолжи вопросом или выбери другую модель)_"
    if length:
        return "\n\n_(ответ упёрся в лимит длины — напиши «продолжай», и я договорю)_"
    return ""


async def _cloud_stream(model: str, system: str, history: list[dict[str, Any]],
                        temperature: Optional[float], top_p: Optional[float],
                        options: dict[str, Any]) -> AsyncIterator[Event]:
    """Стрим облачной модели с честным фоллбэком: если модель недоступна (лимит, 404, нет средств, перегрузка,
    фильтр) ещё до первого токена — пробуем следующую из cloud_candidates() и сообщаем ("switch", {...})."""
    if is_gemini(model) and not gemini_enabled():
        yield ("error", "Gemini не настроен: добавь GEMINI_API_KEY в .env и перезапусти сервер "
                        "(и установи пакет: pip install google-genai).")
        return
    # «только выбранная модель» (переключатель в чате) или FALLBACK_MAX_MODELS — сколько запасных можно пробовать
    strict = bool(options.get("strict_model"))
    skipped = unavailable_reason(model)  # выбранная модель недавно упёрлась в лимит — её пропускают
    if strict:
        if skipped:  # «Без замены»: не добиваем ту же квоту и не подменяем модель — сразу причина
            yield ("error", f"«{model}» сейчас пропускается: {skipped}. Включён режим «Без замены» — "
                            "подожди или выбери другую модель.")
            return
        candidates = [model]
    else:
        candidates = cloud_candidates(model)[:1 + config.FALLBACK_MAX_MODELS]
        if skipped and candidates and candidates[0] != model:
            yield ("switch", {"from": model, "to": candidates[0], "reason": skipped, "code": "пропуск"})
    started = time.monotonic()
    gemini_contents: Optional[list[Any]] = None
    for idx, current in enumerate(candidates):
        if is_gemini(current):
            if gemini_contents is None:
                gemini_contents = _gemini_contents(history)
            attempt = _gemini_attempt(current, system, gemini_contents, temperature, top_p, options)
        else:
            attempt = _compat_attempt(compat_provider(current), current, system, history,  # type: ignore[arg-type]
                                      temperature, top_p, options)
        got_text = False
        fail: dict[str, Any] = {"kind": None, "text": "Модель не ответила."}
        async for kind, value in attempt:
            if kind == "token":
                got_text = True
                yield ("token", value)
            elif kind == "done":
                value["total_duration"] = int((time.monotonic() - started) * 1e9)
                value["requested_model"] = model
                value["fallback"] = current != model
                yield ("done", value)
                return
            elif kind == "status":
                yield ("status", value)
            elif kind == "fail":
                fail = value
        reason = fail.get("kind")
        if reason in SKIP_FOR:
            _mark_exhausted(current, SWITCH_REASON[reason], fail.get("retry_after") or SKIP_FOR[reason])
        if reason:
            log.info("%s: «%s» не ответила — %s", provider_label(current), current, reason_label(reason))
        nxt = next((m for m in candidates[idx + 1:] if not _is_exhausted(m)), None)
        if reason == "timeout" and not config.ALLOW_FALLBACK_ON_TIMEOUT:
            nxt = None  # медленная модель — не перебираем остальные молча, отдаём ошибку с «Повторить»
        if reason in QUOTA_KINDS and idx > 0:
            nxt = None  # запасная тоже упёрлась в лимит (429) — дальше только жечь квоту; сразу понятная ошибка
        if reason and not got_text and nxt:
            yield ("switch", {"from": current, "to": nxt, "reason": SWITCH_REASON.get(reason, reason),
                              "code": REASON_CODE.get(reason, "")})
            continue
        text = fail["text"]
        if reason in REASON_CODE and not got_text:
            text += f" [код: {REASON_CODE[reason]}]"
            if reason in QUOTA_KINDS and idx > 0:
                text += f" Запасная модель тоже упёрлась в лимит — попробуй через минуту."
        yield ("error", text)
        return


async def _gemini_complete(model: str, system: str, user: str, max_tokens: int,
                           temperature: float) -> Optional[str]:
    if not gemini_enabled():
        return None
    # короткие служебные запросы: «думаем» минимально, но с запасом лимита под размышления
    cfg = _gemini_config(system, temperature=temperature, top_p=0.9, max_tokens=max_tokens + 1024, thinking="LOW")
    _READ_TIMEOUT.set(config.GEMINI_TIMEOUT)
    for current in gemini_candidates(model):
        try:
            r = await _gemini_client().aio.models.generate_content(model=current, contents=user, config=cfg)
            return (r.text or "").strip() or None
        except Exception as e:  # noqa: BLE001
            log.warning("Gemini (%s) служебный запрос не удался: %r", current, e)
            kind = _quota_kind(e)
            if kind in SKIP_FOR:
                _mark_exhausted(current, SWITCH_REASON[kind], SKIP_FOR[kind])
            if not kind:
                return None
    return None


# ──────────── OpenAI-совместимые провайдеры: DeepSeek, OpenRouter, OpenAI ────────────

_http: Optional[httpx.AsyncClient] = None


def _compat_http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(proxy=config.CLOUD_PROXY or None,
                                  timeout=httpx.Timeout(config.GEMINI_TIMEOUT_DEEP, connect=20.0))
    return _http


def _compat_headers(p: Provider) -> dict[str, str]:
    h = {"Authorization": f"Bearer {p.key}", "Content-Type": "application/json"}
    if p.id == "openrouter":
        h["X-Title"] = "DARK chat"  # подпись приложения в статистике OpenRouter
    return h


def _compat_messages(system: str, history: list[dict[str, Any]], vision: bool) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in history:
        role = "assistant" if m["role"] == "assistant" else "user"
        images = (m.get("images") or []) if vision else []
        if images:
            parts: list[dict[str, Any]] = [{"type": "image_url", "image_url": {
                "url": f"data:{img['mime']};base64,{img['data']}"}} for img in images]
            parts.append({"type": "text", "text": m["content"]})
            msgs.append({"role": role, "content": parts})
        else:
            msgs.append({"role": role, "content": m["content"]})
    return msgs


_EFFORT_ORDER = ["off", "low", "medium", "high", "max"]


def _apply_reasoning(p: Provider, body: dict[str, Any], effort: str) -> None:
    """Глубина размышлений в формате провайдера. off — без размышлений (быстрее и дешевле)."""
    effort = effort if effort in _EFFORT_ORDER else "high"
    if p.id == "deepseek":
        # DeepSeek: thinking включён по умолчанию; reasoning_effort — low / high / max
        if effort == "off":
            body["thinking"] = {"type": "disabled"}
        else:
            body["thinking"] = {"type": "enabled"}
            body["reasoning_effort"] = {"low": "low", "medium": "high"}.get(effort, effort)
    elif p.id == "openrouter":
        # единый параметр OpenRouter для Claude / GPT / DeepSeek…; размышления в ответ не присылать
        if effort != "off":
            body["reasoning"] = {"effort": "high" if effort == "max" else effort, "exclude": True}
    elif effort != "off":
        body["reasoning_effort"] = "high" if effort == "max" else effort


def _compat_effort(model: str, analysis: bool) -> str:
    if model_tier(model) == "deep":
        return config.COMPAT_REASONING_DEEP_ANALYSIS if analysis else config.COMPAT_REASONING_DEEP
    return config.COMPAT_REASONING_ANALYSIS if analysis else config.COMPAT_REASONING


def _err_message(raw: str) -> str:
    try:
        data = json.loads(raw)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, dict):
            msg = str(err.get("message") or err)
            meta = err.get("metadata") or {}
            if isinstance(meta, dict) and meta.get("raw"):
                msg += f" ({str(meta['raw'])[:200]})"
            return msg
        return str(err)
    except (ValueError, AttributeError):
        return raw.strip()[:300]


def compat_error(p: Provider, model: str, status: int, raw: str) -> dict[str, Any]:
    """Ошибка провайдера → {kind, text}: kind говорит, есть ли смысл пробовать следующую модель."""
    msg = _err_message(raw)
    low = msg.lower()
    key_env = f"{p.id.upper()}_API_KEY"
    if status == 401 or "invalid api key" in low or "authentication" in low:
        return {"kind": None, "text": f"{p.label}: ключ не принят. Проверь {key_env} в .env."}
    if status == 402 or any(w in low for w in ("insufficient", "balance", "credits", "payment required")):
        return {"kind": "balance", "text": f"{p.label}: на счёте нет средств для «{model}». Пополни баланс "
                                           f"или выбери другую модель."}
    if any(m in low for m in REGION_MARKERS) and status in (400, 403, 451):
        return {"kind": None, "text": f"{p.label}: провайдер не пускает запросы из этого региона. "
                                      "Задай CLOUD_PROXY в .env или выбери другую модель."}
    if status == 404 or any(w in low for w in ("model not found", "does not exist", "no endpoints",
                                                "not a valid model", "unknown model")):
        return {"kind": "missing", "text": f"{p.label}: модели «{model}» нет у провайдера или она недоступна ключу. "
                                           f"Поправь {p.id.upper()}_MODELS / {p.id.upper()}_DEEP_MODELS."}
    if status == 429:
        return {"kind": "minute", "text": f"{p.label}: слишком много запросов к «{model}». Подожди минуту."}
    if status in (500, 502, 503, 504, 520, 524, 529):
        return {"kind": "busy", "text": f"{p.label}: «{model}» перегружена или недоступна (ошибка {status}). "
                                        "Попробуй позже или выбери другую модель."}
    if status == 403 and ("moderation" in low or "flagged" in low):
        return {"kind": "blocked", "text": f"{p.label}: запрос отклонён модерацией провайдера."}
    if "context" in low and any(w in low for w in ("length", "too long", "maximum", "exceed")):
        return {"kind": None, "text": f"{p.label}: текст не помещается в окно «{model}». Сократи вложения "
                                      "или уменьши COMPAT_CTX."}
    return {"kind": None, "text": f"{p.label}: ошибка {status}: {msg[:300]}"}


async def _compat_attempt(p: Provider, model: str, system: str, history: list[dict[str, Any]],
                          temperature: Optional[float], top_p: Optional[float],
                          options: dict[str, Any]) -> AsyncIterator[Event]:
    """Одна попытка OpenAI-совместимого провайдера (SSE /chat/completions)."""
    deep = model_tier(model) == "deep"
    max_tokens = int(options.get("max_output_tokens") or (
        config.COMPAT_MAX_OUTPUT_DEEP if deep else config.COMPAT_MAX_OUTPUT))
    body: dict[str, Any] = {"model": model, "messages": _compat_messages(system, history, supports_images(model)),
                            "stream": True, "stream_options": {"include_usage": True}}
    body["max_completion_tokens" if p.id == "openai" else "max_tokens"] = max_tokens
    if temperature is not None:
        body["temperature"] = temperature
    if top_p is not None:
        body["top_p"] = top_p
    if options.get("stop"):
        body["stop"] = list(options["stop"])[:4]
    _apply_reasoning(p, body, _compat_effort(model, options.get("analysis", False)))
    read_timeout = first_token_timeout(model)
    for retry in (False, True):
        got_text = False
        usage: dict[str, Any] = {}
        finish = ""
        try:
            async with _compat_http().stream(
                    "POST", f"{p.base_url}/chat/completions", json=body, headers=_compat_headers(p),
                    timeout=httpx.Timeout(read_timeout, connect=20.0, write=120.0)) as r:
                if r.status_code >= 400:
                    raw = (await r.aread()).decode("utf-8", errors="replace")
                    # модель не умеет заданные размышления — повторяем без них
                    if (not retry and r.status_code in (400, 422)
                            and re.search(r"reasoning|thinking|effort|temperature|top_p", raw, re.I)):
                        for k in ("reasoning", "reasoning_effort", "thinking", "temperature", "top_p"):
                            body.pop(k, None)
                        continue
                    err = compat_error(p, model, r.status_code, raw)
                    log.warning("%s (%s): %s", p.label, model, err["text"])
                    yield ("fail", err)
                    return
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue  # пустые строки и «: OPENROUTER PROCESSING» — служебные
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if chunk.get("error"):
                        err = compat_error(p, model, int(chunk["error"].get("code") or 500)
                                           if str(chunk["error"].get("code") or "").isdigit() else 500,
                                           json.dumps(chunk))
                        if got_text:
                            err["kind"] = None
                        log.warning("%s (%s): %s", p.label, model, err["text"])
                        yield ("fail", err)
                        return
                    usage = chunk.get("usage") or usage
                    for c in chunk.get("choices") or []:
                        text = (c.get("delta") or {}).get("content")  # reasoning_content — мысли, не показываем
                        if text:
                            got_text = True
                            yield ("token", text)
                        finish = c.get("finish_reason") or finish
        except httpx.TimeoutException:
            yield ("fail", {"kind": None, "text": f"{p.label}: «{model}» не ответила за {int(read_timeout)} с. "
                                                  "Попробуй ещё раз или выбери другую модель."})
            return
        except httpx.HTTPError as e:
            log.warning("%s (%s): сеть: %r", p.label, model, e)
            yield ("fail", {"kind": None if got_text else "busy",
                            "text": f"{p.label}: нет связи с провайдером ({type(e).__name__}). "
                                    "Проверь интернет или CLOUD_PROXY."})
            return
        if not got_text:
            if finish == "content_filter":
                yield ("fail", {"kind": "blocked", "text": f"{p.label}: ответ заблокирован фильтром провайдера."})
            else:
                yield ("fail", {"kind": None, "text": f"{p.label}: «{model}» вернула пустой ответ"
                                                      f"{' (лимит ушёл на размышления)' if finish == 'length' else ''}. "
                                                      "Попробуй ещё раз или выбери другую модель."})
            return
        tail = _cut_note(blocked=finish == "content_filter", length=finish == "length")
        if tail:
            yield ("token", tail)
        yield ("done", {"eval_count": usage.get("completion_tokens"), "eval_duration": None,
                        "prompt_eval_count": usage.get("prompt_tokens"), "provider": p.id, "model": model})
        return


def service_model(model: str) -> str:
    """Для служебных запросов (сводка чата, классификатор) дорогую модель не тратим: берём быструю
    модель того же провайдера, а если её нет — быструю Gemini."""
    p = compat_provider(model)
    if not p or model in p.fast:
        return model
    if p.fast:
        return p.fast[0]
    if gemini_enabled() and config.GEMINI_MODELS:
        return config.GEMINI_MODELS[0]
    return model


async def _compat_complete(model: str, system: str, user: str, max_tokens: int,
                           temperature: float) -> Optional[str]:
    p = compat_provider(model)
    if not p:
        return None
    body: dict[str, Any] = {"model": model, "temperature": temperature,
                            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    body["max_completion_tokens" if p.id == "openai" else "max_tokens"] = max_tokens + 512
    _apply_reasoning(p, body, "off")
    try:
        r = await _compat_http().post(f"{p.base_url}/chat/completions", json=body, headers=_compat_headers(p),
                                      timeout=httpx.Timeout(90.0, connect=20.0))
        if r.status_code >= 400:
            err = compat_error(p, model, r.status_code, r.text)
            log.warning("%s (%s) служебный запрос: %s", p.label, model, err["text"])
            if err["kind"] in SKIP_FOR:
                _mark_exhausted(model, SWITCH_REASON[err["kind"]], SKIP_FOR[err["kind"]])
            return None
        choices = r.json().get("choices") or []
        return ((choices[0].get("message") or {}).get("content") or "").strip() or None if choices else None
    except (httpx.HTTPError, ValueError) as e:
        log.warning("%s (%s) служебный запрос не удался: %r", p.label, model, e)
        return None


# ───────────────────────── Ollama ─────────────────────────

async def _ollama_stream(model: str, system: str, history: list[dict[str, str]],
                         temperature: Optional[float], top_p: Optional[float],
                         options: dict[str, Any]) -> AsyncIterator[Event]:
    opts = {"num_ctx": config.NUM_CTX}
    if temperature is not None:
        opts["temperature"] = temperature
    if top_p is not None:
        opts["top_p"] = top_p
    if options.get("num_predict"):
        opts["num_predict"] = options["num_predict"]
    if options.get("stop"):
        opts["stop"] = options["stop"]
    payload = {
        "model": model,
        "stream": True,
        "keep_alive": config.KEEP_ALIVE,
        "messages": [{"role": "system", "content": system}]
        + [{"role": m["role"], "content": m["content"]} for m in history],
        "options": opts,
    }
    try:
        timeout = httpx.Timeout(config.REQUEST_TIMEOUT, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("POST", f"{config.OLLAMA_URL}/api/chat", json=payload) as resp:
                if resp.status_code != 200:
                    raw = (await resp.aread()).decode("utf-8", errors="replace")
                    try:
                        error = json.loads(raw).get("error", raw)
                    except ValueError:
                        error = raw or f"HTTP {resp.status_code}"
                    if resp.status_code == 404 and "not found" in str(error).lower():
                        error = f"Модель «{model}» не установлена. Выполните: ollama pull {model}"
                    yield ("error", str(error))
                    return
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    if data.get("error"):
                        yield ("error", str(data["error"]))
                        return
                    chunk = (data.get("message") or {}).get("content", "")
                    if chunk:
                        yield ("token", chunk)
                    if data.get("done"):
                        yield ("done", {
                            "eval_count": data.get("eval_count"),
                            "eval_duration": data.get("eval_duration"),
                            "prompt_eval_count": data.get("prompt_eval_count"),
                            "total_duration": data.get("total_duration"),
                            "provider": "ollama",
                        })
                        return
                yield ("error", "Ollama оборвала ответ")
    except httpx.ConnectError:
        yield ("error", f"Ollama недоступна по адресу {config.OLLAMA_URL}. Запустите: ollama serve")
    except httpx.TimeoutException:
        yield ("error", "Превышено время ожидания ответа от модели")
    except httpx.HTTPError as e:
        yield ("error", f"Ошибка связи с Ollama: {e}")


async def _ollama_complete(model: str, system: str, user: str, max_tokens: int, temperature: float,
                           timeout: float) -> Optional[str]:
    payload = {
        "model": model,
        "stream": False,
        "keep_alive": config.KEEP_ALIVE,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        # тот же num_ctx, что у чата: иначе Ollama перезагрузит модель
        "options": {"temperature": temperature, "top_p": 0.9, "num_ctx": config.NUM_CTX,
                    "num_predict": max_tokens},
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0)) as client:
            r = await client.post(f"{config.OLLAMA_URL}/api/chat", json=payload)
            r.raise_for_status()
            return ((r.json().get("message") or {}).get("content") or "").strip() or None
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Ollama (%s) служебный запрос не удался: %r", model, e)
        return None


# ───────────────────────── общий интерфейс ─────────────────────────

def stream_chat(model: str, system: str, history: list[dict[str, str]], *,
                temperature: Optional[float] = None, top_p: Optional[float] = None,
                options: Optional[dict[str, Any]] = None) -> AsyncIterator[Event]:
    """options: num_predict (только Ollama), max_output_tokens и analysis (облако), stop."""
    if is_cloud(model):
        return _cloud_stream(model, system, history, temperature, top_p, options or {})
    return _ollama_stream(model, system, history, temperature, top_p, options or {})


async def complete(model: str, system: str, user: str, *, max_tokens: int, temperature: float = 0.2,
                   timeout: Optional[float] = None) -> Optional[str]:
    if is_gemini(model):
        return await _gemini_complete(model, system, user, max_tokens, temperature)
    if compat_provider(model):
        result = await _compat_complete(service_model(model), system, user, max_tokens, temperature)
        if result is None and gemini_enabled() and config.GEMINI_MODELS:
            return await _gemini_complete(config.GEMINI_MODELS[0], system, user, max_tokens, temperature)
        return result
    return await _ollama_complete(model, system, user, max_tokens, temperature,
                                  timeout or config.REQUEST_TIMEOUT)
