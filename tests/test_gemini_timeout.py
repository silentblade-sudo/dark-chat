"""Автотесты: таймауты и повторы Gemini, понятные сообщения об ошибках, отбор долгой памяти в промпт.

Запуск (из корня проекта):  python -m unittest discover -s tests -v
Сеть не нужна: клиент Gemini подменён, база — временная (общая настройка — в test_access).
"""
import asyncio
import json
import unittest

import httpx

from test_access import Base, M  # noqa: F401 — окружение и временная база настраиваются там

from server import auth, config, llm, memory

MODEL = "gemini-3.6-flash"


class FakeStream:
    """Ответ SDK: асинхронный поток кусков с текстом."""

    def __init__(self, texts, fail_after=None):
        self.texts, self.fail_after = list(texts), fail_after

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for i, t in enumerate(self.texts):
            if self.fail_after is not None and i == self.fail_after:
                raise httpx.ReadTimeout("read timeout")
            part = type("P", (), {"text": t, "thought": False})()
            cand = type("C", (), {"finish_reason": "STOP", "content": type("X", (), {"parts": [part]})()})()
            yield type("Chunk", (), {"candidates": [cand], "usage_metadata": None, "prompt_feedback": None})()


class FakeClient:
    """Подмена genai.Client: script — что делать на каждом вызове (исключение или FakeStream)."""

    def __init__(self, script):
        self.script, self.calls = list(script), 0
        self.aio = type("Aio", (), {})()
        self.aio.models = self

    async def generate_content_stream(self, **kw):
        self.calls += 1
        step = self.script.pop(0) if self.script else self.script_last
        self.script_last = step
        if isinstance(step, BaseException):
            raise step
        return step


def run(gen):
    async def collect():
        return [e async for e in gen]
    return asyncio.run(collect())


class GeminiTimeouts(unittest.TestCase):
    def setUp(self):
        self.saved = (config.GEMINI_RETRIES, config.GEMINI_RETRY_BACKOFF, llm._client, llm._gemini_client,
                      config.GEMINI_API_KEY, llm.cloud_candidates, config.ALLOW_FALLBACK_ON_TIMEOUT,
                      config.FALLBACK_MAX_MODELS)
        config.GEMINI_RETRIES, config.GEMINI_RETRY_BACKOFF = 2, 0.0
        config.GEMINI_API_KEY = config.GEMINI_API_KEY or "test-key"

    def tearDown(self):
        (config.GEMINI_RETRIES, config.GEMINI_RETRY_BACKOFF, llm._client, llm._gemini_client,
         config.GEMINI_API_KEY, llm.cloud_candidates, config.ALLOW_FALLBACK_ON_TIMEOUT,
         config.FALLBACK_MAX_MODELS) = self.saved

    def use(self, *script):
        fake = FakeClient(script)
        llm._gemini_client = lambda: fake
        return fake

    def attempt(self):
        return run(llm._gemini_attempt(MODEL, "sys", [], 0.7, 0.9, {}))

    def test_timeout_error_message_is_clear(self):
        for e in (TimeoutError(), asyncio.TimeoutError(), httpx.ReadTimeout("x")):
            text = llm.gemini_error_text(e, MODEL)
            self.assertNotIn("непредвиденная", text)
            self.assertIn("не прислала данных", text)
            self.assertIn("Повторить", text)
        self.assertIn("подключиться", llm.gemini_error_text(httpx.ConnectTimeout("x"), MODEL))

    def test_retry_after_timeout_then_success(self):
        fake = self.use(TimeoutError(), FakeStream(["При", "вет"]))
        events = self.attempt()
        kinds = [k for k, _ in events]
        self.assertEqual(fake.calls, 2)
        self.assertEqual(kinds[0], "status")
        self.assertIn("повтор 1/2", events[0][1])
        self.assertEqual("".join(v for k, v in events if k == "token"), "Привет")
        self.assertEqual(kinds[-1], "done")

    def test_retries_on_504_from_google(self):
        if llm.genai_errors is None:
            self.skipTest("google-genai не установлен")
        err = llm.genai_errors.ServerError(504, {"error": {"code": 504, "message": "Deadline", "status": "DEADLINE_EXCEEDED"}})
        fake = self.use(err, FakeStream(["ok"]))
        self.assertEqual(self.attempt()[-1][0], "done")
        self.assertEqual(fake.calls, 2)

    def test_all_attempts_time_out(self):
        fake = self.use(TimeoutError(), TimeoutError(), TimeoutError(), FakeStream(["never"]))
        events = self.attempt()
        self.assertEqual(fake.calls, 3)  # 1 + GEMINI_RETRIES
        self.assertEqual([k for k, _ in events], ["status", "status", "fail"])
        fail = events[-1][1]
        self.assertEqual(fail["kind"], "timeout")
        self.assertIn("Попыток: 3", fail["text"])
        self.assertNotIn("непредвиденная", fail["text"])

    def test_no_retry_for_bad_key(self):
        if llm.genai_errors is None:
            self.skipTest("google-genai не установлен")
        err = llm.genai_errors.ClientError(401, {"error": {"code": 401, "message": "API key not valid",
                                                          "status": "UNAUTHENTICATED"}})
        fake = self.use(err, FakeStream(["ok"]))
        events = self.attempt()
        self.assertEqual(fake.calls, 1)
        self.assertEqual(events[-1][0], "fail")
        self.assertIn("ключ", events[-1][1]["text"])

    def test_no_retry_after_text_started(self):
        fake = self.use(FakeStream(["Начало ", "конец"], fail_after=1), FakeStream(["дубль"]))
        events = self.attempt()
        self.assertEqual(fake.calls, 1)  # повтор задублировал бы уже показанный текст
        self.assertEqual(events[0], ("token", "Начало "))
        self.assertIn("оборвался", events[-1][1]["text"])

    def test_cloud_stream_reports_error_and_switches_model(self):
        self.use(TimeoutError(), TimeoutError(), TimeoutError())
        llm.cloud_candidates = lambda m: [MODEL]
        events = run(llm._cloud_stream(MODEL, "sys", [{"role": "user", "content": "q"}], 0.7, 0.9, {}))
        self.assertEqual([k for k, _ in events], ["status", "status", "error"])
        # с запасной моделью — честный переход на неё, если ALLOW_FALLBACK_ON_TIMEOUT включён
        config.ALLOW_FALLBACK_ON_TIMEOUT = True
        self.use(TimeoutError(), TimeoutError(), TimeoutError(), FakeStream(["ok"]))
        llm.cloud_candidates = lambda m: [MODEL, "gemini-3.1-flash-lite"]
        events = run(llm._cloud_stream(MODEL, "sys", [{"role": "user", "content": "q"}], 0.7, 0.9, {}))
        switch = next(v for k, v in events if k == "switch")
        self.assertEqual(switch["to"], "gemini-3.1-flash-lite")
        self.assertIn("таймаут", switch["reason"])
        self.assertEqual(events[-1][0], "done")
        self.assertEqual(events[-1][1]["requested_model"], MODEL)
        self.assertTrue(events[-1][1]["fallback"])

    def stream(self, **options):
        return run(llm._cloud_stream(MODEL, "sys", [{"role": "user", "content": "q"}], 0.7, 0.9, options))

    def test_timeout_does_not_fall_back_by_default(self):
        config.ALLOW_FALLBACK_ON_TIMEOUT = False
        fake = self.use(TimeoutError(), TimeoutError(), TimeoutError(), FakeStream(["запасная"]))
        llm.cloud_candidates = lambda m: [MODEL, "gemini-3.1-flash-lite", "gemini-x"]
        events = self.stream()
        self.assertFalse(any(k == "switch" for k, _ in events))
        self.assertEqual(events[-1][0], "error")
        self.assertEqual(fake.calls, 3)  # только повторы выбранной модели

    def test_strict_model_never_switches(self):
        if llm.genai_errors is None:
            self.skipTest("google-genai не установлен")
        busy = llm.genai_errors.ServerError(503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}})
        llm.cloud_candidates = lambda m: [MODEL, "gemini-3.1-flash-lite"]
        fake = self.use(busy, FakeStream(["запасная"]))
        events = self.stream(strict_model=True)
        self.assertEqual([k for k, _ in events], ["error"])
        self.assertEqual(fake.calls, 1)
        # без флага перегрузка переключает на запасную
        fake = self.use(busy, FakeStream(["запасная"]))
        events = self.stream()
        self.assertEqual(events[-1][0], "done")
        self.assertTrue(events[-1][1]["fallback"])
        self.assertEqual(events[-1][1]["model"], "gemini-3.1-flash-lite")

    def test_fallback_limited_by_max_models(self):
        if llm.genai_errors is None:
            self.skipTest("google-genai не установлен")
        busy = lambda: llm.genai_errors.ServerError(503, {"error": {"code": 503, "message": "o", "status": "UNAVAILABLE"}})
        config.FALLBACK_MAX_MODELS = 1
        llm.cloud_candidates = lambda m: [MODEL, "gemini-a", "gemini-b", "gemini-c"]
        fake = self.use(busy(), busy(), busy(), busy())
        events = self.stream()
        self.assertEqual(sum(1 for k, _ in events if k == "switch"), 1)
        self.assertEqual(fake.calls, 2)
        self.assertEqual(events[-1][0], "error")


class SplitTimeouts(unittest.TestCase):
    def test_transport_sets_connect_and_read_separately(self):
        seen = {}

        def handler(request):
            seen.update(request.extensions["timeout"])
            return httpx.Response(200, text="ok")

        async def go(read):
            llm._READ_TIMEOUT.set(read)
            async with httpx.AsyncClient(transport=llm._SplitTimeouts(httpx.MockTransport(handler))) as c:
                await c.get("https://example.test/", timeout=900)  # таймаут SDK «на всё» не используется

        asyncio.run(go(config.GEMINI_TIMEOUT_DEEP))
        self.assertEqual(seen["connect"], config.GEMINI_CONNECT_TIMEOUT)
        self.assertEqual(seen["read"], config.GEMINI_TIMEOUT_DEEP)
        self.assertLess(seen["connect"], seen["read"])

    def test_sdk_uses_httpx_not_whole_stream_aiohttp_timeout(self):
        if llm.genai is None:
            self.skipTest("google-genai не установлен")
        saved_client, saved_key = llm._client, config.GEMINI_API_KEY
        try:
            llm._client, config.GEMINI_API_KEY = None, "test-key"
            client = llm._gemini_client()
            self.assertFalse(client._api_client._use_aiohttp())
        finally:
            llm._client, config.GEMINI_API_KEY = saved_client, saved_key

    def test_read_timeout_depends_on_model_tier(self):
        self.assertEqual(llm.first_token_timeout(config.GEMINI_MODELS[0]), config.GEMINI_TIMEOUT)
        if config.GEMINI_DEEP_MODELS:
            self.assertEqual(llm.first_token_timeout(config.GEMINI_DEEP_MODELS[0]), config.GEMINI_TIMEOUT_DEEP)


class MemoryInPrompt(unittest.TestCase):
    def item(self, i, content, priority=5, pinned=False, category="fact"):
        return {"id": i, "content": content, "priority": priority, "pinned": pinned, "category": category,
                "updated_at": f"2026-12-01 00:00:{i:02d}"}

    def test_relevant_and_important_first_with_limit(self):
        items = [self.item(i, f"обычная запись номер {i}", priority=3) for i in range(1, 60)]
        items.append(self.item(70, "Бюджет на ремонт квартиры: 300 тысяч", priority=2))
        items.append(self.item(71, "Закреплённое правило", priority=1, pinned=True))
        items.append(self.item(72, "Важная цель года", priority=10, category="goal"))
        got = memory.rank_memory(items, ["сколько денег в бюджете на ремонт?"], limit=10)
        self.assertEqual(len(got), 10)
        self.assertEqual(got[0]["id"], 71)   # закреплённые — первыми
        self.assertEqual(got[1]["id"], 70)   # затем самое релевантное вопросу
        self.assertEqual(got[2]["id"], 72)   # затем важное

    def test_cloud_prompt_memory_is_capped(self):
        self.assertLessEqual(M._memory_limit(MODEL), config.MEMORY_PROMPT_LIMIT)
        self.assertLessEqual(M._memory_budget(MODEL), int(config.MEMORY_PROMPT_MAX_CHARS / 2.3))


def api_error(code, status, message):
    cls = llm.genai_errors.ServerError if code >= 500 else llm.genai_errors.ClientError
    return cls(code, {"error": {"code": code, "message": message, "status": status}})


class FallbackReasons(unittest.TestCase):
    """503 (перегрузка у Google) и 429 (наш лимит RPM/RPD) — разные причины, и в журнале, и в метаданных."""

    def setUp(self):
        if llm.genai_errors is None:
            self.skipTest("google-genai не установлен")
        self.saved = (llm._gemini_client, config.GEMINI_API_KEY, llm.cloud_candidates, config.FALLBACK_MAX_MODELS,
                      config.GEMINI_RETRIES)
        config.GEMINI_API_KEY = config.GEMINI_API_KEY or "test-key"
        config.FALLBACK_MAX_MODELS, config.GEMINI_RETRIES = 3, 0
        llm._exhausted_until.clear()

    def tearDown(self):
        (llm._gemini_client, config.GEMINI_API_KEY, llm.cloud_candidates, config.FALLBACK_MAX_MODELS,
         config.GEMINI_RETRIES) = self.saved
        llm._exhausted_until.clear()

    def test_503_then_429_reasons_and_stop(self):
        a, b, c = "gemini-a", "gemini-b", "gemini-c"
        fake = FakeClient([
            api_error(503, "UNAVAILABLE", "The model is overloaded. Please try again later."),
            api_error(429, "RESOURCE_EXHAUSTED", "Quota exceeded for metric: generate_content_free_tier_requests, "
                                                 "limit: 15. Please retry in 37.2s."),
            FakeStream(["не должна вызываться"]),
        ])
        llm._gemini_client = lambda: fake
        llm.cloud_candidates = lambda m: [a, b, c]
        with self.assertLogs("dark_chat.llm", level="INFO") as logs:
            events = run(llm._cloud_stream(a, "sys", [{"role": "user", "content": "q"}], 0.7, 0.9, {}))
        kinds = [k for k, _ in events]
        self.assertEqual(kinds, ["switch", "error"])  # после 429 на запасной — сразу ошибка, без третьей модели
        self.assertEqual(fake.calls, 2)
        switch = events[0][1]
        self.assertEqual((switch["from"], switch["to"], switch["code"]), (a, b, "503"))
        self.assertIn("перегрузка", switch["reason"])
        self.assertNotIn("лимит", switch["reason"])
        err = events[1][1]
        self.assertIn("[код: 429 RPM]", err)
        self.assertIn("слишком много запросов", err)
        self.assertNotIn("перегруж", err)
        text = "\n".join(logs.output)
        self.assertIn(f"«{a}» не ответила — перегрузка у провайдера [503]", text)
        self.assertIn(f"«{b}» не ответила — лимит запросов в минуту (RPM) [429 RPM]", text)
        # квоту b не добиваем мгновенно: модель пропускается на время, названное Google
        self.assertTrue(llm._is_exhausted(b))
        until = llm._exhausted_until[b][0]
        import time as _t
        self.assertAlmostEqual(until - _t.time(), 37.2, delta=3)
        self.assertFalse(llm._is_exhausted(a))  # 503 — не наш лимит, модель не блокируем

    def test_first_model_429_still_tries_one_fallback(self):
        fake = FakeClient([api_error(429, "RESOURCE_EXHAUSTED", "limit: 15. Please retry in 20s."), FakeStream(["ok"])])
        llm._gemini_client = lambda: fake
        llm.cloud_candidates = lambda m: ["gemini-a", "gemini-b"]
        events = run(llm._cloud_stream("gemini-a", "sys", [{"role": "user", "content": "q"}], 0.7, 0.9, {}))
        self.assertEqual(events[0][1]["code"], "429 RPM")
        self.assertEqual(events[-1][0], "done")


    def test_skipped_model_announced_and_strict_mode_honest(self):
        llm._mark_exhausted("gemini-a", llm.SWITCH_REASON["minute"], 30)
        llm.cloud_candidates = lambda m: ["gemini-b", "gemini-a"]  # пропущенная — в конце, как в cloud_candidates
        fake = FakeClient([FakeStream(["ok"])])
        llm._gemini_client = lambda: fake
        events = run(llm._cloud_stream("gemini-a", "sys", [{"role": "user", "content": "q"}], 0.7, 0.9, {}))
        self.assertEqual(events[0], ("switch", {"from": "gemini-a", "to": "gemini-b",
                                                "reason": llm.SWITCH_REASON["minute"], "code": "пропуск"}))
        self.assertTrue(events[-1][1]["fallback"])
        # «Без замены»: ни подмены модели, ни запроса в ту же квоту
        fake = FakeClient([FakeStream(["ok"])])
        llm._gemini_client = lambda: fake
        events = run(llm._cloud_stream("gemini-a", "sys", [{"role": "user", "content": "q"}], 0.7, 0.9,
                                       {"strict_model": True}))
        self.assertEqual([k for k, _ in events], ["error"])
        self.assertIn("RPM", events[0][1])
        self.assertEqual(fake.calls, 0)


class ActivitySummaryCache(unittest.TestCase):
    def test_one_read_per_summary_and_cached(self):
        from server import activity
        calls = []
        saved = activity.db.list_activity

        def counting(**kw):
            calls.append(kw)
            return []

        activity.db.list_activity = counting
        activity.invalidate()
        try:
            activity.summary(days=7)
            self.assertEqual(len(calls), 1)  # раньше — два чтения журнала на каждый опрос
            activity.summary(days=7)
            self.assertEqual(len(calls), 1)  # повтор в пределах SUMMARY_TTL — из кэша
            activity.invalidate()
            activity.summary(days=7)
            self.assertEqual(len(calls), 2)
        finally:
            activity.db.list_activity = saved
            activity.invalidate()

    def test_firebase_log_read_is_shared(self):
        from server import firebase_db as F
        gets = []

        class FakeFb:
            def get(self, path, **kw):
                gets.append((path, kw))
                return {"a0000000001": {"id": 1, "timestamp": "2026-12-19T10:00:00+00:00", "user_id": "u",
                                        "is_incident": True, "reviewed_by_owner": False}}

            def patch(self, path, data):
                pass

        saved = F._fb
        F._fb = lambda: FakeFb()
        F._drop_activity_cache()
        try:
            F.list_activity(limit=100)
            F.list_activity(incidents_only=True, unreviewed_only=True)
            self.assertEqual(len(gets), 1)
            self.assertEqual(gets[0][1].get("limitToLast"), "3000")
            F.mark_activity_reviewed()
            F.list_activity()
            self.assertEqual(len(gets), 2)  # после «прочитано» — свежее чтение
        finally:
            F._fb = saved
            F._drop_activity_cache()


class Prompts(unittest.TestCase):
    def test_no_moralizing_rules(self):
        from server import prompts
        for text in (prompts.CORE_RULES, prompts.GEMINI_RULES, prompts.DARK_STRATEGIST):
            self.assertIn("дисклеймер", text)
        self.assertIn("морал", prompts.CONFLICT_INSTRUCTIONS)
        self.assertNotIn("настаивай на верном шаге.", prompts.OWNER_INTERLOCUTOR)

    def test_builtin_preset_auto_updates(self):
        import hashlib
        from server import prompts
        cur = hashlib.sha256(prompts.DARK_STRATEGIST.encode()).hexdigest()
        self.assertNotIn(cur, prompts.PREVIOUS_PROMPT_HASHES["dark-strategist"])
        self.assertIn("bd59ef82d05afb459e5efba14012215198693b688d8dee27174e130e6c18f6a8",
                      prompts.PREVIOUS_PROMPT_HASHES["dark-strategist"])


class ChatTimeoutSse(Base):
    """Таймаут доходит до интерфейса: понятная причина, вопрос снят (кнопка «Повторить» его отправит)."""

    @classmethod
    def setUpClass(cls):
        auth.LIMITER.reset()  # предыдущие тесты проверяли блокировку перебора с того же адреса
        super().setUpClass()

    def test_timeout_event_and_status(self):
        async def timed_out(model, system, history, **kw):
            yield ("status", "Gemini «x»: не ответила вовремя — повтор 1/2…")
            yield ("error", llm.gemini_error_text(TimeoutError(), model))

        saved = M.llm.stream_chat
        M.llm.stream_chat = timed_out
        try:
            r = self.c.post("/api/chat/stream", json={"message": "долгий вопрос", "model": MODEL}, headers=self.owner)
        finally:
            M.llm.stream_chat = saved
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-transform", r.headers["cache-control"])
        self.assertEqual(r.headers["x-accel-buffering"], "no")
        events = [json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:")]
        self.assertTrue(any(e["type"] == "status" and "повтор 1/2" in e["message"] for e in events))
        err = next(e for e in events if e["type"] == "error")
        self.assertIn("не прислала данных", err["message"])
        self.assertNotIn("непредвиденная", err["message"])
        self.assertTrue(err["user_message_removed"])

    def test_strict_model_flag_reaches_model_call(self):
        seen = {}

        async def capture(model, system, history, **kw):
            seen.update(kw.get("options") or {})
            seen["system"] = system
            yield ("token", "ок")
            yield ("done", {"model": model, "requested_model": model, "fallback": False})

        saved = M.llm.stream_chat
        M.llm.stream_chat = capture
        try:
            r = self.c.post("/api/chat/stream", json={"message": "вопрос", "model": MODEL, "strict_model": True},
                            headers=self.owner)
        finally:
            M.llm.stream_chat = saved
        self.assertEqual(r.status_code, 200)
        self.assertTrue(seen.get("strict_model"))
        self.assertIn("дисклеймер", seen["system"])

    def test_fallback_reason_in_stats_and_log(self):
        async def switched(model, system, history, **kw):
            yield ("switch", {"from": "gemini-a", "to": "gemini-b", "reason": "перегрузка у провайдера", "code": "503"})
            yield ("token", "ок")
            yield ("done", {"model": "gemini-b", "requested_model": "gemini-a", "fallback": True})

        saved = M.llm.stream_chat
        M.llm.stream_chat = switched
        try:
            with self.assertLogs("dark_chat", level="INFO") as logs:
                r = self.c.post("/api/chat/stream", json={"message": "вопрос", "model": MODEL}, headers=self.owner)
        finally:
            M.llm.stream_chat = saved
        events = [json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:")]
        done = next(e for e in events if e["type"] == "done")
        self.assertEqual(done["stats"]["switches"], [{"from": "gemini-a", "to": "gemini-b",
                                                      "reason": "перегрузка у провайдера", "code": "503"}])
        self.assertTrue(any("фолбэк: gemini-a→gemini-b (перегрузка у провайдера [503])" in line
                            for line in logs.output))


if __name__ == "__main__":
    unittest.main()
