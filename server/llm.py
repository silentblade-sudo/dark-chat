"""Провайдеры моделей: локальная Ollama и облачный Google Gemini (SDK google-genai).

Единый интерфейс для main.py:
- stream_chat(...)  — потоковый ответ; отдаёт события ("token", str) / ("done", stats) / ("error", str);
- complete(...)     — разовый короткий запрос (классификатор переписки, сводка начала чата);
- context_window()  — сколько токенов истории можно отдать модели.
Модель Gemini определяется по имени: всё, что начинается с «gemini», идёт в Google.
"""
from __future__ import annotations

import base64

import json
import logging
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
    return (model or "").strip().lower().startswith("gemini")


def gemini_enabled() -> bool:
    return bool(config.GEMINI_API_KEY) and genai is not None


def context_window(model: str) -> int:
    """Окно, под которое режется история. У Gemini оно огромное, но держим разумный предел."""
    return config.GEMINI_CTX if is_gemini(model) else config.NUM_CTX


def ollama_enabled() -> bool:
    """В облачном режиме локальной Ollama нет — сервер её даже не опрашивает."""
    return not config.CLOUD_MODE


def default_model() -> str:
    """Модель по умолчанию: в облаке DEFAULT_MODEL из Ollama бессмысленна — берём первую Gemini."""
    if config.CLOUD_MODE and not is_gemini(config.DEFAULT_MODEL) and config.GEMINI_MODELS:
        return config.GEMINI_MODELS[0]
    return config.DEFAULT_MODEL


# ───────────── дневные лимиты Gemini и фоллбэк между моделями ─────────────
# Google обнуляет дневные квоты бесплатного ключа в полночь по тихоокеанскому времени (~08:00 UTC).
# Модель, упёршуюся в дневной лимит, до сброса пропускаем — не тратим на неё лишний запрос.
_exhausted_until: dict[str, float] = {}


def _next_quota_reset() -> float:
    now = time.time()
    day = 86400
    reset = (now // day) * day + 8 * 3600  # сегодня 08:00 UTC
    return reset if reset > now else reset + day


def _mark_exhausted(model: str) -> None:
    _exhausted_until[model] = _next_quota_reset()
    log.warning("Gemini: дневной лимит «%s» исчерпан — до сброса квоты модель пропускается", model)


def _is_exhausted(model: str) -> bool:
    until = _exhausted_until.get(model)
    if until and until > time.time():
        return True
    _exhausted_until.pop(model, None)
    return False


def gemini_candidates(model: str) -> list[str]:
    """Запрошенная модель, затем остальные из GEMINI_MODELS. Исчерпанные — в конец (вдруг квоту сбросили)."""
    ordered = [model] + [m for m in config.GEMINI_MODELS if m != model]
    fresh = [m for m in ordered if not _is_exhausted(m)]
    return fresh + [m for m in ordered if m not in fresh]


def _quota_kind(e: BaseException) -> Optional[str]:
    """«day» — дневной лимит, «minute» — поминутный 429, «busy» — 503 перегрузка; иначе None."""
    if genai_errors is None or not isinstance(e, genai_errors.APIError):
        return None
    if e.code == 429:
        low = str(e.message or "").lower().replace(" ", "")
        return "day" if "perday" in low else "minute"
    if e.code == 503 or (e.status or "") == "UNAVAILABLE":
        return "busy"
    return None


# ───────────────────────── Gemini ─────────────────────────

_client: Any = None


def _gemini_client() -> Any:
    global _client
    if _client is None:
        _client = genai.Client(
            api_key=config.GEMINI_API_KEY,
            http_options=genai_types.HttpOptions(
                timeout=int(config.GEMINI_TIMEOUT * 1000),
                # без повторов: на бесплатном ключе 429 — это обычно дневной лимит, повтор его только жжёт,
                # а человек должен сразу увидеть причину и переключить модель
                retry_options=genai_types.HttpRetryOptions(attempts=1),
            ),
        )
    return _client


def supports_images(model: str) -> bool:
    """Картинки умеют смотреть модели Gemini; локальные модели Ollama (qwen) — нет."""
    return is_gemini(model)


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
            genai_types.SafetySetting(category=c, threshold="BLOCK_ONLY_HIGH")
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
        if "location" in low or "region" in low or "country" in low:
            return "Gemini недоступен из твоего региона. Используй локальную модель Ollama (или VPN)."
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
        if code == 404:
            return f"Gemini: модель «{model}» недоступна для твоего ключа. Выбери другую в списке."
        if code == 403:
            return "Gemini: доступ запрещён (403). Проверь, что для ключа включён Gemini API."
        if code and code >= 500:
            return f"Gemini: ошибка на стороне Google ({code}). Попробуй ещё раз чуть позже."
        return f"Gemini: ошибка {code} {status}: {msg[:200]}"
    if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "Нет связи с Google Gemini — проверь интернет. Локальные модели Ollama работают офлайн."
    if isinstance(e, httpx.TimeoutException):
        return "Gemini слишком долго не отвечает. Попробуй ещё раз или выбери локальную модель."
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


async def _gemini_stream(model: str, system: str, history: list[dict[str, str]],
                         temperature: Optional[float], top_p: Optional[float],
                         options: dict[str, Any]) -> AsyncIterator[Event]:
    """Стрим ответа Gemini. Если модель упёрлась в лимит (429) или перегружена (503) ещё до первого
    токена — автоматически пробуем следующую модель из GEMINI_MODELS и сообщаем об этом событием
    ("switch", {...})."""
    if not gemini_enabled():
        yield ("error", "Gemini не настроен: добавь GEMINI_API_KEY в .env и перезапусти сервер "
                        "(и установи пакет: pip install google-genai).")
        return
    max_tokens = int(options.get("max_output_tokens") or config.GEMINI_MAX_OUTPUT)
    cfg = _gemini_config(system, temperature=temperature, top_p=top_p, max_tokens=max_tokens,
                         stop=options.get("stop"), thinking=options.get("thinking") or config.GEMINI_THINKING)
    contents = _gemini_contents(history)
    candidates = gemini_candidates(model)
    started = time.monotonic()
    for idx, current in enumerate(candidates):
        usage: Any = None
        got_text = False
        blocked: Optional[str] = None
        try:
            stream = await _gemini_client().aio.models.generate_content_stream(
                model=current, contents=contents, config=cfg)
            async for chunk in stream:
                usage = getattr(chunk, "usage_metadata", None) or usage
                blocked = blocked or _blocked_reason(chunk)
                text = ""
                for c in getattr(chunk, "candidates", None) or []:
                    for p in (getattr(getattr(c, "content", None), "parts", None) or []):
                        if getattr(p, "text", None) and not getattr(p, "thought", False):
                            text += p.text
                if text:
                    got_text = True
                    yield ("token", text)
        except Exception as e:  # noqa: BLE001 — всё превращаем в понятную ошибку для чата
            log.warning("Gemini (%s): %r", current, e)
            kind = _quota_kind(e)
            if kind == "day":
                _mark_exhausted(current)
            nxt = candidates[idx + 1] if idx + 1 < len(candidates) else None
            if kind and not got_text and nxt:
                reason = {"day": "дневной лимит исчерпан", "minute": "лимит запросов в минуту",
                          "busy": "модель перегружена"}[kind]
                yield ("switch", {"from": current, "to": nxt, "reason": reason})
                continue
            yield ("error", gemini_error_text(e, current))
            return
        if not got_text:
            if blocked:
                yield ("error", f"Gemini отказался отвечать: сработал фильтр безопасности ({blocked}). "
                                "Переформулируй или выбери локальную модель.")
            else:
                yield ("error", "Gemini вернул пустой ответ. Попробуй ещё раз или выбери другую модель.")
            return
        out = int(getattr(usage, "candidates_token_count", 0) or 0)
        yield ("done", {
            "eval_count": out or None,
            # Gemini присылает текст крупными кусками — «ток/с» по ним бессмысленны, показываем время ответа
            "eval_duration": None,
            "prompt_eval_count": getattr(usage, "prompt_token_count", None),
            "total_duration": int((time.monotonic() - started) * 1e9),
            "provider": "gemini",
            "model": current,
        })
        return


async def _gemini_complete(model: str, system: str, user: str, max_tokens: int,
                           temperature: float) -> Optional[str]:
    if not gemini_enabled():
        return None
    # короткие служебные запросы: «думаем» минимально, но с запасом лимита под размышления
    cfg = _gemini_config(system, temperature=temperature, top_p=0.9, max_tokens=max_tokens + 1024, thinking="LOW")
    for current in gemini_candidates(model):
        try:
            r = await _gemini_client().aio.models.generate_content(model=current, contents=user, config=cfg)
            return (r.text or "").strip() or None
        except Exception as e:  # noqa: BLE001
            log.warning("Gemini (%s) служебный запрос не удался: %r", current, e)
            kind = _quota_kind(e)
            if kind == "day":
                _mark_exhausted(current)
            if not kind:
                return None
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
    """options: num_predict (только Ollama), max_output_tokens и thinking (только Gemini), stop."""
    if is_gemini(model):
        return _gemini_stream(model, system, history, temperature, top_p, options or {})
    return _ollama_stream(model, system, history, temperature, top_p, options or {})


async def complete(model: str, system: str, user: str, *, max_tokens: int, temperature: float = 0.2,
                   timeout: Optional[float] = None) -> Optional[str]:
    if is_gemini(model):
        return await _gemini_complete(model, system, user, max_tokens, temperature)
    return await _ollama_complete(model, system, user, max_tokens, temperature,
                                  timeout or config.REQUEST_TIMEOUT)
