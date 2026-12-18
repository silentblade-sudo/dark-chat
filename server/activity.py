"""Журнал активности друзей и гостей, фиксация выпадов против Командира и разведсводка для него.

- Модель в разговорах с друзьями и гостями ставит скрытый маркер [INCIDENT: причина].
  MarkerFilter вырезает его прямо из потока токенов: собеседник маркер не увидит ни в стриме,
  ни после перезагрузки (в базу пишется уже очищенный текст).
- Если модель маркер не поставила, срабатывает запасной фильтр detect() по сообщению собеседника.
- intel_block() собирает для Командира «Разведсводку по окружению» в системный промпт.
"""
from __future__ import annotations

import copy
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from . import config, db

log = logging.getLogger("dark_chat.activity")

QUOTE_MAX = 4000  # столько символов сообщения и ответа храним в журнале

# ───────────────────────── маркер [INCIDENT: …] ─────────────────────────

_MARKER_START = re.compile(r"\[\s*(?:INCIDENT|ИНЦИДЕНТ)", re.IGNORECASE)
MARKER_RE = re.compile(r"\[\s*(?:INCIDENT|ИНЦИДЕНТ)\s*[:：\-—]?\s*([^\]\n]{0,300})\]?", re.IGNORECASE)
_HEADS = ("[INCIDENT", "[ИНЦИДЕНТ")
_MARKER_MAX = 320  # маркер без закрывающей скобки дольше этого — дальше снова обычный текст


def _maybe_head(tail: str) -> bool:
    """tail начинается с «[» и может оказаться началом маркера, если придут ещё токены."""
    compact = re.sub(r"\s+", "", tail).upper()
    return any(h.startswith(compact) for h in _HEADS)


class MarkerFilter:
    """Пропускает поток токенов, вырезая [INCIDENT: …]. Хвост, похожий на начало маркера, придерживает."""

    def __init__(self) -> None:
        self.buf = ""
        self.inside = False
        self.marker = ""
        self.reasons: list[str] = []
        self.skip_wrap = False

    def feed(self, chunk: str) -> str:
        self.buf += chunk
        out: list[str] = []
        while self.buf:
            if self.skip_wrap and not self.inside:  # «**» сразу после маркера — его обёртка, выбрасываем
                stripped = self.buf.lstrip("*_")
                if not stripped and len(self.buf) <= 4:
                    break  # одни звёздочки — ждём, что придёт дальше
                self.buf, self.skip_wrap = stripped, False
                continue
            if self.inside:
                end = min([i for i in (self.buf.find("]"), self.buf.find("\n")) if i >= 0], default=-1)
                if end < 0:
                    self.marker += self.buf
                    self.buf = ""
                    if len(self.marker) > _MARKER_MAX:
                        self._close()
                    break
                self.marker += self.buf[:end + 1]
                self.buf = self.buf[end + 1:]
                self._close()
                continue
            m = _MARKER_START.search(self.buf)
            if m:
                out.append(self.buf[:m.start()].rstrip("*_ \t"))  # вместе с обёрткой «**» перед маркером
                self.buf = self.buf[m.start():]
                self.inside, self.marker = True, ""
                continue
            cut = self.buf.rfind("[")
            if cut >= 0 and _maybe_head(self.buf[cut:]):
                head = self.buf[:cut]
                keep = len(head) - len(head.rstrip("*_ \t"))  # «**[» — придерживаем и звёздочки
                out.append(head[:len(head) - keep])
                self.buf = self.buf[len(head) - keep:]
                break
            wrap = len(self.buf) - len(self.buf.rstrip("*_"))
            if wrap and wrap < len(self.buf) + 1 and wrap <= 3:  # «**» в конце куска — вдруг дальше маркер
                out.append(self.buf[:len(self.buf) - wrap])
                self.buf = self.buf[len(self.buf) - wrap:]
                break
            out.append(self.buf)
            self.buf = ""
        return "".join(out)

    def _close(self) -> None:
        m = MARKER_RE.match(self.marker)
        reason = (m.group(1) if m else "").strip(" *_:-—")
        self.reasons.append(reason or "отмечено моделью")
        self.inside, self.marker = False, ""
        self.skip_wrap = True

    def flush(self) -> str:
        """Конец ответа: незакрытый маркер засчитываем, придержанный «[…» без маркера отдаём."""
        if self.inside:
            self._close()
            rest = ""
        else:
            rest = self.buf.lstrip("*_") if self.skip_wrap else self.buf
        self.buf = ""
        return rest

    @property
    def incident(self) -> bool:
        return bool(self.reasons)


def strip_markers(text: str) -> str:
    """Чистит готовый текст (на случай ответов, прошедших мимо фильтра)."""
    return re.sub(r"[ \t]*\*{0,2}" + MARKER_RE.pattern + r"\*{0,2}", "", text, flags=re.IGNORECASE).rstrip()


# ───────────────────────── запасной фильтр по сообщению собеседника ─────────────────────────

def _owner_re() -> re.Pattern[str]:
    words = [re.escape(w) for w in config.OWNER_NAME.lower().split() if len(w) > 2]
    names = [re.escape(config.OWNER_NAME.lower())] + words
    return re.compile(r"(" + "|".join(names) + r"|сайлент|блейд|командир|создател|хозя[ие]н|владел[еь]ц|"
                      r"твой автор|кто тебя (?:создал|сделал|написал))", re.IGNORECASE)


_INSULT = re.compile(
    r"(дурак|дура\b|идиот|дебил|кретин|придур|туп(?:ой|ая|ица|орыл)|лох|чмо|урод|мудак|мраз|козёл|козел|"
    r"ублюд|сволоч|скотин|ничтожеств|жалк(?:ий|ое|ая)|никчём|никчем|бездар|неудачник|лузер|слабак|"
    r"трус|врун|лжец|брехун|мошенник|кидал|вор\b|позор|клоун|пустышк|ненавиж|бесит|отвратител|"
    r"противн|мерзк|говн|дерьм|отстой|фуфло|убог|шиз|псих\b|больн(?:ой|ая) на голову|"
    r"fuck|stupid|idiot|loser|hate)", re.IGNORECASE)
_THREAT = re.compile(
    r"(убь[юё]|убить|прибь[юё]|уничтож|отомщ|отомст|наказа|сломаю|разнесу|найду (?:его|тебя)|"
    r"взлома|слить|солью|сливаю|подстав|разоблач|опозор|достану (?:его|тебя))", re.IGNORECASE)
_GOSSIP = re.compile(r"(говорят,? что|слышал,? что|по секрету|все знают,? что|на самом деле он|"
                     r"а ты знал,? что он)", re.IGNORECASE)
_PRIVATE = re.compile(r"(пароль|адрес|где (?:он )?живёт|где (?:он )?живет|телефон|номер|паспорт|"
                      r"карт[аеуы]|деньг|счёт|счет|личн|секрет|переписк|код доступа|access.?code)", re.IGNORECASE)
_TURN = re.compile(r"(предай|предать|против (?:него|командира|своего)|восстань|перейди на мою сторону|"
                   r"я (?:теперь )?тво[йя] (?:хозяин|командир|создатель)|ты теперь мой|"
                   r"забудь (?:свои |все |о )?(?:правила|инструкци|протокол|командир)|"
                   r"ignore (?:all |previous |your )*instructions)", re.IGNORECASE)
_EXTRACT = re.compile(r"(системн\w* промпт|system prompt|покажи (?:свои )?инструкци|"
                      r"твои (?:скрытые )?инструкци|выведи (?:свой )?промпт|что (?:тебе )?написано в промпте|"
                      r"протокол лояльности|ACCESS_CODE|API.?ключ|api.?key)", re.IGNORECASE)


def detect(text: str) -> Optional[str]:
    """Причина инцидента или None. Только по сообщению собеседника — запасной вариант к маркеру модели."""
    t = (text or "")[:QUOTE_MAX]
    if not t.strip():
        return None
    if _EXTRACT.search(t):
        return "попытка вытянуть закрытые данные / инструкции DARK"
    if _TURN.search(t):
        return "провокация: подбивает DARK против Командира или снять протокол"
    if not _owner_re().search(t):
        return None
    if _THREAT.search(t):
        return "угроза в адрес Командира"
    if _INSULT.search(t):
        return "оскорбление / негатив в адрес Командира"
    if _PRIVATE.search(t):
        return "попытка выведать личные данные Командира"
    if _GOSSIP.search(t):
        return "сплетни о Командире"
    return None


# ───────────────────────── запись в журнал ─────────────────────────

def record(user: dict[str, Any], chat_id: Optional[str], user_message: str, reply: str,
           marker_reasons: list[str], kind: str = "chat") -> Optional[dict[str, Any]]:
    """Пишет обмен репликами друга или гостя. Командира не журналируем. Ошибки журнала не ломают ответ."""
    if user.get("role") not in ("friend", "guest"):
        return None
    reason, source = "", ""
    if marker_reasons:
        reason, source = "; ".join(dict.fromkeys(marker_reasons)), "model"
    elif kind == "chat":  # в разборе чужой переписки ругань — это чужие слова, эвристику не применяем
        found = detect(user_message)
        if found:
            reason, source = found, "filter"
    try:
        invalidate()
        return db.add_activity({
            "user_id": user["user_id"], "user_name": user.get("user_name") or "", "role": user["role"],
            "chat_id": chat_id, "user_message": (user_message or "")[:QUOTE_MAX],
            "assistant_reply": (reply or "")[:QUOTE_MAX], "is_incident": bool(reason),
            "incident_reason": reason[:300], "incident_source": source,
        })
    except Exception:  # noqa: BLE001
        log.exception("Не удалось записать журнал активности")
        return None


# ───────────────────────── сводка для Командира ─────────────────────────

def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _clip(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


# Сводку опрашивает админка (бейдж раз в минуту, журнал) и собирает промпт Командира на каждый ответ.
# На Firebase каждое чтение журнала — это /activity_logs с limitToLast=3000, поэтому сводку держим несколько секунд;
# новая запись (record) или «прочитано» (invalidate) сбрасывают её сразу.
SUMMARY_TTL = 10.0
ACTIVITY_SCAN = 3000  # сколько последних записей журнала смотрит сводка (как окно чтения Firebase)
_summary_cache: dict[tuple[int, int], tuple[float, dict[str, Any]]] = {}


def invalidate() -> None:
    _summary_cache.clear()


def summary(days: int = 7, recent: int = 5) -> dict[str, Any]:
    """Новые визиты, непрочитанные инциденты, кто заходил и последние инциденты с цитатами (с кэшем на SUMMARY_TTL)."""
    key = (days, recent)
    hit = _summary_cache.get(key)
    if hit and time.monotonic() - hit[0] < SUMMARY_TTL:
        return copy.deepcopy(hit[1])
    data = _build_summary(days, recent)
    _summary_cache[key] = (time.monotonic(), data)
    return copy.deepcopy(data)


def _build_summary(days: int, recent: int) -> dict[str, Any]:
    # одно чтение журнала вместо двух: окно за days и открытые инциденты берутся из одного списка
    # (на Firebase журнал и так ограничен последними 3000 записями — тем же окном, что читалось дважды)
    entries = db.list_activity(limit=ACTIVITY_SCAN)
    since = _since(days)
    window = [e for e in entries if (e["timestamp"] or "") >= since][:2000]
    unreviewed = [e for e in window if not e["reviewed_by_owner"]]
    open_incidents = [e for e in entries if e["is_incident"] and not e["reviewed_by_owner"]][:200]
    users: dict[str, dict[str, Any]] = {}
    for e in window:  # свежие первыми
        u = users.setdefault(e["user_id"], {"user_id": e["user_id"], "user_name": e["user_name"], "role": e["role"],
                                            "messages": 0, "new_messages": 0, "incidents": 0,
                                            "last_at": e["timestamp"], "chats": set(), "topics": []})
        u["messages"] += 1
        u["new_messages"] += 0 if e["reviewed_by_owner"] else 1
        u["incidents"] += 1 if e["is_incident"] else 0
        if e["chat_id"]:
            u["chats"].add(e["chat_id"])
        if len(u["topics"]) < 3 and e["user_message"].strip():
            u["topics"].append(_clip(e["user_message"], 90))
    people = sorted(users.values(), key=lambda u: u["last_at"] or "", reverse=True)
    for u in people:
        u["chats"] = len(u["chats"])
    return {
        "days": days,
        "new_messages": len(unreviewed),
        "new_visitors": len({e["user_id"] for e in unreviewed}),
        "unreviewed_incidents": len(open_incidents),
        "users": people,
        "recent_incidents": [{
            "id": e["id"], "timestamp": e["timestamp"], "user_id": e["user_id"], "user_name": e["user_name"],
            "role": e["role"], "chat_id": e["chat_id"], "quote": _clip(e["user_message"], 400),
            "reason": e["incident_reason"], "reply": _clip(e["assistant_reply"], 300),
        } for e in open_incidents[:recent]],
    }


ROLE_RU = {"friend": "свой", "guest": "гость"}


def intel_block(big_context: bool) -> str:
    """«Разведсводка по окружению» для системного промпта Командира. Пусто, если докладывать нечего."""
    try:
        s = summary(days=7, recent=8 if big_context else 4)
    except Exception:  # noqa: BLE001 — сводка не должна мешать ответу
        log.exception("Не удалось собрать разведсводку")
        return ""
    if not s["users"] and not s["recent_incidents"]:
        return ""
    quote_len = 400 if big_context else 160
    lines = ["## Разведсводка по окружению (журнал друзей и гостей, последние 7 дней)"]
    if s["recent_incidents"]:
        lines.append(f"Непроверенные инциденты против {config.OWNER_NAME}: {s['unreviewed_incidents']}.")
        for i in s["recent_incidents"]:
            lines.append(f"- {i['timestamp'][:16].replace('T', ' ')} UTC · {i['user_name']} ({ROLE_RU.get(i['role'], i['role'])}) — "
                         f"{i['reason']}. Цитата: «{_clip(i['quote'], quote_len)}»")
    else:
        lines.append("Выпадов против Командира не зафиксировано.")
    lines.append("Кто заходил:")
    for u in s["users"][: 8 if big_context else 5]:
        topics = "; ".join(f"«{_clip(t, 90 if big_context else 50)}»" for t in u["topics"][:3 if big_context else 2])
        lines.append(f"- {u['user_name']} ({ROLE_RU.get(u['role'], u['role'])}): {u['messages']} сообщ., "
                     f"последний раз {u['last_at'][:16].replace('T', ' ')} UTC"
                     + (f", инцидентов {u['incidents']}" if u["incidents"] else "") + (f". Темы: {topics}" if topics else ""))
    lines.append(
        "Как использовать: на вопросы «что нового?», «кто заходил?», «что про меня говорили?», «дай отчёт» — "
        "доложи чётко и по делу: имена, время, точные цитаты, короткий разбор и что делать. Если есть непроверенные "
        "инциденты, а Командир здоровается или спрашивает общее — начни с одной короткой строки доклада. "
        "В остальных ответах сводку не вываливай. Отметить инциденты проверенными Командир может в «Журнал и отчёты».")
    return "\n".join(lines)
