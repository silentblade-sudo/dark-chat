"""Прикреплённые к сообщению файлы и документы (JSON, TXT, MD, CSV, LOG и другие текстовые форматы),
а также фото и скриншоты (PNG, JPG, WEBP, GIF) — их Gemini получает как изображения.

Файл приходит от клиента уже прочитанным как текст. Здесь он проверяется, урезается до безопасных
лимитов и сохраняется рядом с сообщением. Для модели содержимое оборачивается в блок с именем файла
и дополнительно ужимается под окно контекста конкретной модели (у Ollama оно маленькое).
"""
from __future__ import annotations

import base64
import binascii
import json
from typing import Any, Callable, Optional

from pydantic import BaseModel, Field

from . import config

ALLOWED_EXT = {
    "json", "txt", "md", "markdown", "csv", "tsv", "log", "xml", "yaml", "yml",
    "ini", "toml", "html", "htm", "sql", "py", "js", "ts",
}
LANG = {"json": "json", "csv": "csv", "tsv": "tsv", "xml": "xml", "yaml": "yaml", "yml": "yaml",
        "ini": "ini", "toml": "toml", "html": "html", "htm": "html", "sql": "sql", "py": "python",
        "js": "javascript", "ts": "typescript", "md": "markdown", "markdown": "markdown"}
IMAGE_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
              "gif": "image/gif"}
_MAGIC = (  # сигнатуры: расширению не верим, смотрим на сами байты
    (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"),
)
KIND = {"json": "JSON", "csv": "таблица CSV", "tsv": "таблица TSV", "log": "лог", "md": "Markdown",
        "markdown": "Markdown", "txt": "текст"}


class Attachment(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    ext: Optional[str] = Field(None, max_length=16)
    mime: Optional[str] = Field(None, max_length=100)
    # сырой предел запроса; сохраняется не больше config.ATTACH_MAX_CHARS
    content: str = Field("", max_length=2_000_000)
    # картинка: base64 без префикса data:… (до ~5 МБ после сжатия в браузере)
    data: Optional[str] = Field(None, max_length=7_500_000)


def is_image(att: dict[str, Any]) -> bool:
    return att.get("kind") == "image"


def _sniff(raw: bytes) -> Optional[str]:
    for sig, mime in _MAGIC:
        if raw.startswith(sig):
            return mime
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _image(a: Attachment, name: str, ext: str) -> dict[str, Any]:
    payload = (a.data or a.content or "").strip()
    if payload.startswith("data:"):
        payload = payload.split(",", 1)[-1]
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise AttachmentError(f"Картинка «{name}» повреждена (не base64).")
    if not raw:
        raise AttachmentError(f"Картинка «{name}» пустая.")
    if len(raw) > config.ATTACH_IMAGE_MAX_BYTES:
        raise AttachmentError(f"Картинка «{name}» больше {config.ATTACH_IMAGE_MAX_BYTES // (1024 * 1024)} МБ.")
    mime = _sniff(raw)
    if mime is None:
        raise AttachmentError(f"«{name}» не похож на PNG, JPG, WEBP или GIF.")
    return {"name": name, "ext": ext, "kind": "image", "mime": mime, "bytes": len(raw),
            "data": base64.b64encode(raw).decode("ascii")}


class AttachmentError(ValueError):
    pass


def _ext(a: Attachment) -> str:
    """Расширение по имени файла (надёжнее, чем то, что прислал клиент)."""
    if "." in a.name:
        return a.name.rsplit(".", 1)[-1].lower()
    return (a.ext or "").lower().lstrip(".")


def normalize(items: list[Attachment]) -> list[dict[str, Any]]:
    """Проверяет и готовит файлы к сохранению. Бросает AttachmentError с понятным текстом."""
    if len(items) > config.ATTACH_MAX_FILES:
        raise AttachmentError(f"Можно прикрепить не больше {config.ATTACH_MAX_FILES} файлов к сообщению.")
    out: list[dict[str, Any]] = []
    left = config.ATTACH_MAX_TOTAL_CHARS
    image_bytes = 0
    for a in items:
        name = a.name.replace("\\", "/").rsplit("/", 1)[-1].strip()[:200] or "файл"
        ext = _ext(a)
        if ext in IMAGE_MIME:
            img = _image(a, name, ext)
            image_bytes += img["bytes"]
            if image_bytes > config.ATTACH_IMAGE_MAX_TOTAL:
                raise AttachmentError("Слишком тяжёлые картинки в одном сообщении — отправь их по частям.")
            out.append(img)
            continue
        if ext not in ALLOWED_EXT:
            raise AttachmentError(f"Формат «.{ext or '?'}» не поддерживается. Можно: картинки "
                                  + ", ".join(f".{e}" for e in IMAGE_MIME) + " и файлы "
                                  + ", ".join(f".{e}" for e in sorted(ALLOWED_EXT)) + ".")
        text = a.content.replace("\r\n", "\n").replace("\x00", "")
        if not text.strip():
            raise AttachmentError(f"Файл «{name}» пустой.")
        original = len(text)
        json_valid: Optional[bool] = None
        if ext == "json":
            try:
                data = json.loads(text)
                json_valid = True
                pretty = json.dumps(data, ensure_ascii=False, indent=2)
                # красиво, если влезает; иначе компактно — те же данные без лишних пробелов
                text = pretty if len(pretty) <= config.ATTACH_MAX_CHARS else json.dumps(
                    data, ensure_ascii=False, separators=(",", ":"))
            except ValueError:
                json_valid = False  # отправляем как обычный текст
        limit = min(config.ATTACH_MAX_CHARS, left)
        if limit <= 0:
            raise AttachmentError("Слишком много текста во вложениях — прикрепи файлы поменьше.")
        truncated = len(text) > limit
        if truncated:
            text = text[:limit]
        left -= len(text)
        out.append({"name": name, "ext": ext, "chars": original, "content": text,
                    "truncated": truncated, "json_valid": json_valid})
    return out


def _describe(att: dict[str, Any]) -> str:
    ext = att.get("ext") or ""
    kind = KIND.get(ext, f".{ext}")
    if ext == "json":
        kind = "JSON" if att.get("json_valid") else "JSON с ошибкой синтаксиса — передан как текст"
    return f"{kind}, {att.get('chars', len(att.get('content', '')))} символов"


def image_note(att: dict[str, Any], vision: bool, sent: bool) -> str:
    size = att.get("bytes") or 0
    kb = f"{size / 1024 / 1024:.1f} МБ" if size >= 1024 * 1024 else f"{max(1, size // 1024)} КБ"
    what = f"[Прикреплено изображение: «{att.get('name')}» ({(att.get('mime') or '').split('/')[-1].upper()}, {kb})"
    if vision and sent:
        return what + " — передано тебе как картинка, смотри и читай его.]"
    if vision:
        return what + " — это старая картинка чата, сейчас её содержимое тебе не передано.]"
    return what + (" — текущая модель не умеет смотреть картинки. Честно скажи об этом и предложи "
                   "переключиться на Gemini; не выдумывай, что на ней.]")


def model_text(content: str, attachments: Optional[list[dict[str, Any]]], budget_tokens: int,
               clip: Callable[[str, int], str], count: Callable[[str], int],
               vision: bool = False, images_sent: bool = False) -> str:
    """Текст сообщения для модели: слова человека + блоки файлов, ужатые до budget_tokens.
    Картинки сюда не попадают — только строка-пометка (сами байты идут отдельной частью для Gemini)."""
    if not attachments:
        return content
    notes = [image_note(a, vision, images_sent) for a in attachments if is_image(a)]
    attachments = [a for a in attachments if not is_image(a)]
    if not attachments:
        text = content.strip() or "Человек прислал изображение без комментария."
        return text + "\n\n" + "\n".join(notes)
    # маленькие файлы берут сколько нужно, остаток бюджета делят большие
    order = sorted(range(len(attachments)), key=lambda i: count(attachments[i].get("content") or ""))
    left, shares = budget_tokens, {}
    for n, i in enumerate(order):
        share = max(200, left // (len(order) - n))
        shares[i] = min(share, count(attachments[i].get("content") or ""))
        left -= shares[i]
    blocks = []
    for i, att in enumerate(attachments):
        body = att.get("content") or ""
        shown = clip(body, max(200, shares[i]))
        cut = shown != body or att.get("truncated")
        note = (f"\n[Файл длинный: модели показаны начало и конец, примерно {count(shown)} токенов "
                f"из ~{count(body)}{' (и он был урезан при загрузке)' if att.get('truncated') else ''}.]"
                if cut else "")
        lang = LANG.get(att.get("ext") or "", "")
        if att.get("ext") == "json" and not att.get("json_valid"):
            lang = ""
        blocks.append(f"[Прикреплённый файл: «{att['name']}» ({_describe(att)})]\n"
                      f"```{lang}\n{shown}\n```{note}")
    text = content.strip()
    files = "\n\n".join(notes + blocks)
    return f"{text}\n\n{files}" if text else f"Человек прислал файл без комментария.\n\n{files}"
