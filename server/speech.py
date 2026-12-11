"""Подготовка текста ответа к озвучке: без заголовка-названия, служебных меток и markdown-разметки.

Сообщение в чате не меняется — чистится только копия, которая уходит в синтез речи.
Та же логика есть в client/app.js (cleanForSpeech); здесь — страховка для любых клиентов /api/tts.
"""
from __future__ import annotations

import re

# «DARK:», «DARK Стратег —», «Ассистент:» и т.п. в начале ответа
_LABEL_RE = re.compile(r"^\s*(?:DARK(?:\s+(?:Стратег|чат|Strategist))?|Ассистент|Assistant|Ответ|Answer)\s*[:—–-]\s*",
                       re.IGNORECASE)
# служебные пометки сервера, например «_[ответ прерван]_»
_SERVICE_RE = re.compile(r"_?\[(?:ответ прерван|ответ не получен)[^\]]*\]_?", re.IGNORECASE)


def _strip_title(text: str) -> str:
    """Убирает первую строку, если это заголовок-название: «# …» или целиком жирная строка «**…**»."""
    lines = text.lstrip("\n").split("\n")
    if len(lines) > 1:
        first = lines[0].strip()
        if re.match(r"^#{1,6}\s+\S", first) or re.fullmatch(r"(\*\*|__)[^*_\n]{1,120}\1:?", first):
            return "\n".join(lines[1:])
    return text


def clean_for_speech(md: str) -> str:
    t = _SERVICE_RE.sub(" ", str(md or ""))
    t = _strip_title(t)
    t = _LABEL_RE.sub("", t.lstrip())
    t = re.sub(r"(`{3,}|~{3,})[\s\S]*?(?:\1|$)", "\nФрагмент кода пропущен.\n", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)              # картинки
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)           # ссылки → текст ссылки
    t = re.sub(r"https?://\S+", " ссылка ", t)
    t = re.sub(r"</?[a-zA-Z][^>]*>", " ", t)                 # html-теги
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", t)              # заголовки
    t = re.sub(r"(?m)^\s*>\s?", "", t)                       # цитаты
    t = re.sub(r"(?m)^\s*([-*+•]|\d+[.)])\s+", "", t)        # маркеры списков
    t = re.sub(r"(?m)^\s*([-*_]\s*){3,}$", "\n", t)          # горизонтальные линии
    t = re.sub(r"\*\*|__|~~|\*|(?<!\w)_|_(?!\w)", "", t)     # жирный/курсив (snake_case не трогаем)
    t = t.replace("|", ", ")                                 # таблицы
    t = re.sub(r"[<>{}\[\]\\^=#@$%&]", " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s*\n+\s*", ". ", t)                        # строки → паузы
    t = re.sub(r"([.!?…:;,])(\s*\.)+", r"\1", t)
    t = re.sub(r"\s+([.,!?…:;])", r"\1", t)                 # «думай .» → «думай.»
    return re.sub(r"^[.\s]+", "", t).strip()
