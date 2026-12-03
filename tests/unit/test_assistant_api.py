import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import date
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from loguru import logger
from pydantic import SecretStr
from redis.exceptions import ConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from src.api.exception_handlers import register_exception_handlers
from src.api.v1.routers.assistant import router
from src.core.config import settings
from src.domain.exceptions.batch import BatchNotFoundError
from src.domain.exceptions.work_center import WorkCenterNotFoundError
from src.storage.assistant_cache import AssistantCache
from src.storage.rate_limiter import RateLimit, RateLimitDecision


@contextmanager
def capture_assistant_requests():
    records = []
    sink_id = logger.add(
        lambda message: records.append(message.record["extra"]),
        filter=lambda record: record["extra"].get("event") == "assistant_request",
    )
    try:
        yield records
    finally:
        logger.remove(sink_id)


class AssistantApiTests(TestCase):
    def setUp(self):
        self.entered = False
        self.exited = False
        self.read = AsyncMock(
            return_value=SimpleNamespace(
                total_products=10,
                aggregated_products=8,
                pending_products=2,
                aggregation_percent=80.0,
                timeline=SimpleNamespace(products_per_hour=4.0),
            )
        )

        @asynccontextmanager
        async def statistics_service():
            self.entered = True
            try:
                yield SimpleNamespace(get_statistics=self.read)
            finally:
                self.exited = True

        self.search_read = AsyncMock(
            return_value=(
                [
                    {
                        "id": 101,
                        "batch_number": 41,
                        "batch_date": "2026-11-10",
                        "work_center_id": 7,
                        "is_closed": False,
                    },
                ],
                2,
            )
        )

        self.search_count = AsyncMock(return_value=0)

        @asynccontextmanager
        async def search_service():
            yield SimpleNamespace(
                list_batches=self.search_read, count_batches=self.search_count
            )

        self.bound = Mock()
        self.bound.ainvoke = AsyncMock(
            return_value=AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "get_batch_statistics",
                        "args": {"batch_id": 1},
                        "id": "call-1",
                        "type": "tool_call",
                    }
                ],
            )
        )
        self.model = Mock()
        self.model.bind_tools.return_value = self.bound
        self.model._client.aclose = AsyncMock()
        for target, value in (
            ("rate_limit_enabled", True),
            ("assistant_local_enabled", False),
            ("assistant_api_key", SecretStr("client-test-key")),
            ("gigachat_auth_key", SecretStr("provider-test-key")),
        ):
            p = patch.object(settings, target, value)
            p.start()
            self.addCleanup(p.stop)
        self.quota = AsyncMock(return_value=RateLimitDecision(True, 0))
        self.cache = AsyncMock(spec=AssistantCache)
        self.cache.get.return_value = None
        self.cache.try_acquire.return_value = True
        for target, kwargs in (
            ("src.api.dependencies.assistant.assistant_cache", {"new": self.cache}),
            (
                "src.api.dependencies.assistant.assistant_rate_limiter.check_sliding",
                {"new": self.quota},
            ),
            (
                "src.integrations.llm.factory.GigaChat",
                {"return_value": self.model},
            ),
            (
                "src.api.dependencies.assistant.batch_search_service",
                {"new": search_service},
            ),
            (
                "src.api.dependencies.assistant.batch_analytics_service",
                {"new": statistics_service},
            ),
        ):
            p = patch(target, **kwargs)
            value = p.start()
            if target.endswith("GigaChat"):
                self.create_model = value
            self.addCleanup(p.stop)
        app = FastAPI()
        self.app = app
        register_exception_handlers(app)
        app.include_router(router, prefix="/api/v1")
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.headers = {"X-API-Key": "client-test-key"}

    def ask(self, payload=None, headers=None):
        return self.client.post(
            "/api/v1/assistant/ask",
            headers=self.headers if headers is None else headers,
            json={"question": "ID 1?"} if payload is None else payload,
        )

    def test_success_and_resources_closed(self):
        response = self.ask({"question": "  ID 1?  "})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "answered")
        self.assertEqual(
            data["data"], {"batch_id": 1, "total": 10, "aggregated": 8, "remaining": 2}
        )
        self.assertTrue(self.entered and self.exited)
        self.assertEqual(self.bound.ainvoke.call_args.args[0][-1].content, "ID 1?")
        self.model._client.aclose.assert_awaited_once()

    def test_database_context_is_not_open_during_model_request(self):
        reply = self.bound.ainvoke.return_value

        async def choose_tool(_messages):
            self.assertFalse(self.entered)
            return reply

        self.bound.ainvoke.side_effect = choose_tool
        self.assertEqual(self.ask().status_code, 200)
        self.assertTrue(self.exited)

    def test_local_mode_accepts_loopback_without_client_key(self):
        with (
            patch.object(settings, "assistant_local_enabled", True),
            patch.object(settings, "assistant_api_key", None),
            TestClient(
                self.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)
            ) as client,
        ):
            response = client.post("/api/v1/assistant/ask", json={"question": "ID 1?"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "answered")

    def test_local_mode_does_not_bypass_key_for_external_peer_or_host(self):
        for peer, origin in (
            ("192.0.2.10", "http://127.0.0.1"),
            ("127.0.0.1", "http://external.example"),
        ):
            with (
                self.subTest(peer=peer, origin=origin),
                patch.object(settings, "assistant_local_enabled", True),
                TestClient(self.app, base_url=origin, client=(peer, 50000)) as client,
            ):
                response = client.post(
                    "/api/v1/assistant/ask", json={"question": "ID 1?"}
                )
                self.assertEqual(response.status_code, 401)
        self.create_model.assert_not_called()

    def test_wrong_or_missing_key_does_not_create_model(self):
        for headers in ({}, {"X-API-Key": "wrong"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.ask(headers=headers).status_code, 401)
        self.create_model.assert_not_called()
        self.quota.assert_not_awaited()
        self.bound.ainvoke.assert_not_awaited()

    def test_quota_returns_429_before_creating_the_model(self):
        self.quota.return_value = RateLimitDecision(False, 16)
        response = self.ask()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "16")
        self.assertEqual(response.json()["detail"]["code"], "rate_limited")
        self.quota.assert_awaited_once_with(
            "default-client", RateLimit("assistant", 20)
        )
        self.create_model.assert_not_called()
        self.cache.get.assert_not_awaited()

    def test_quota_returns_503_when_redis_is_unavailable(self):
        self.quota.side_effect = ConnectionError("Redis unavailable")
        self.assertEqual(self.ask().status_code, 503)
        self.create_model.assert_not_called()
        self.cache.get.assert_not_awaited()

    def test_repeat_uses_cached_answer_and_still_consumes_quota(self):
        stored = {}

        async def finish(key, owner, result):
            stored[key] = result

        self.cache.get.side_effect = stored.get
        self.cache.finish.side_effect = finish

        with capture_assistant_requests() as records:
            first = self.ask()
            second = self.ask()

        self.assertEqual((first.status_code, second.status_code), (200, 200))
        fresh = first.json()
        cached_response = second.json()
        self.assertFalse(fresh["cached"])
        self.assertIsNotNone(fresh["as_of"])
        first_id = fresh.pop("trace_id")
        second_id = cached_response.pop("trace_id")
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(first.headers["X-Trace-ID"], first_id)
        self.assertEqual(second.headers["X-Trace-ID"], second_id)
        self.assertEqual(cached_response, {**fresh, "cached": True})
        self.assertEqual(
            [record["trace_id"] for record in records], [first_id, second_id]
        )
        self.assertEqual([record["outcome"] for record in records], ["answered"] * 2)
        self.assertEqual([record["cached"] for record in records], [False, True])
        self.assertEqual(
            [record["executed_tools"] for record in records],
            [["get_batch_statistics"], []],
        )
        for record in records:
            self.assertGreaterEqual(record["duration_ms"], 0)
            self.assertNotIn("question", record)
            self.assertNotIn("api_key", record)
        self.assertEqual(self.quota.await_count, 2)
        self.create_model.assert_called_once()
        self.bound.ainvoke.assert_awaited_once()

    def test_cache_error_after_quota_still_allows_fresh_answer(self):
        self.cache.get.side_effect = ConnectionError("Cache unavailable")
        response = self.ask()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["cached"])
        self.bound.ainvoke.assert_awaited_once()
        self.cache.try_acquire.assert_not_awaited()

    def test_rechecks_cache_after_acquiring_the_lease(self):
        first = self.ask()
        self.assertEqual(first.status_code, 200)
        cached = self.cache.finish.await_args.args[2]
        self.cache.get.side_effect = [None, cached]

        second = self.ask()

        fresh = first.json()
        cached_response = second.json()
        self.assertNotEqual(fresh.pop("trace_id"), cached_response.pop("trace_id"))
        self.assertEqual(cached_response, {**fresh, "cached": True})
        self.create_model.assert_called_once()
        self.assertIsNone(self.cache.finish.await_args.args[2])

    def test_waiting_for_a_cached_answer_times_out_without_creating_a_model(self):
        self.cache.try_acquire.return_value = False
        with patch.object(settings, "assistant_timeout_seconds", 0.01):
            response = self.ask()
        self.assertEqual(response.status_code, 504)
        self.create_model.assert_not_called()
        self.cache.finish.assert_not_awaited()

    def test_waiting_for_a_cache_lease_uses_the_same_deadline_as_the_model(self):
        response_message = self.bound.ainvoke.return_value
        self.cache.try_acquire.side_effect = [False, True]

        async def slow_model(_messages):
            await asyncio.sleep(0.15)
            return response_message

        self.bound.ainvoke.side_effect = slow_model
        with patch.object(settings, "assistant_timeout_seconds", 0.2):
            response = self.ask()
        self.assertEqual(response.status_code, 504)
        self.bound.ainvoke.assert_awaited_once()

    def test_lost_lease_reply_releases_owned_lock_before_fallback(self):
        owners = {}

        async def acquire(key, owner, *, lease_ms):
            if key in owners:
                return False
            owners[key] = owner
            if self.cache.try_acquire.await_count == 1:
                raise RedisTimeoutError("SET applied but Redis reply was lost")
            return True

        async def finish(key, owner, _result):
            if owners.get(key) == owner:
                del owners[key]

        self.cache.try_acquire.side_effect = acquire
        self.cache.finish.side_effect = finish

        first = self.ask()
        self.assertEqual(first.status_code, 200)
        key, owner = self.cache.try_acquire.await_args.args
        self.cache.finish.assert_awaited_once_with(key, owner, None)
        self.assertFalse(owners)

        second = self.ask()
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.cache.try_acquire.await_count, 2)
        self.assertFalse(owners)

    def test_local_and_key_requests_use_separate_quota_buckets(self):
        self.assertEqual(self.ask().status_code, 200)
        with (
            patch.object(settings, "assistant_local_enabled", True),
            TestClient(
                self.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)
            ) as client,
        ):
            response = client.post("/api/v1/assistant/ask", json={"question": "ID 1?"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [call.args[0] for call in self.quota.await_args_list],
            ["default-client", "local"],
        )

    def test_invalid_questions_do_not_call_model(self):
        for payload in (
            {},
            {"question": "  "},
            {"question": "a" * 2001},
            {"question": 123},
            {"question": "ID 1?", "model": "other"},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.ask(payload).status_code, 422)
        self.bound.ainvoke.assert_not_awaited()
        self.assertFalse(self.entered)

    def test_missing_configuration(self):
        for name in ("assistant_api_key", "gigachat_auth_key"):
            with self.subTest(name=name), patch.object(settings, name, None):
                self.assertEqual(self.ask().status_code, 503)
        self.create_model.assert_not_called()

    def test_missing_batch_is_domain_result(self):
        self.read.side_effect = BatchNotFoundError(1)
        response = self.ask()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "not_found")
        self.assertIsNone(response.json()["data"])
        self.assertTrue(self.exited)

    def test_unverified_text_is_not_exposed(self):
        self.bound.ainvoke.return_value = AIMessage(content="Осталось 999 изделий.")
        response = self.ask()
        self.assertEqual(response.json()["status"], "insufficient_data")
        self.assertNotIn("999", response.text)
        self.read.assert_not_awaited()

    def test_provider_failure_is_sanitized(self):
        self.bound.ainvoke.side_effect = httpx.ConnectError("private provider details")
        with capture_assistant_requests() as records:
            response = self.ask()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)
        self.assertEqual(len(records), 1)
        self.assertEqual(response.headers["X-Trace-ID"], records[0]["trace_id"])
        self.model._client.aclose.assert_awaited_once()
        self.cache.finish.assert_awaited_once()
        self.assertIsNone(self.cache.finish.await_args.args[2])

    def test_timeout(self):
        self.bound.ainvoke.side_effect = httpx.ReadTimeout("private timeout")
        with capture_assistant_requests() as records:
            response = self.ask()
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json(), {"detail": "Истекло время обработки вопроса"})
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(response.headers["X-Trace-ID"], record["trace_id"])
        self.assertEqual(record["outcome"], "timeout")
        self.assertEqual(record["error_type"], "AssistantTimeoutError")
        self.assertGreaterEqual(record["duration_ms"], 0)
        self.assertNotIn("private timeout", str(record))

    def test_total_deadline(self):
        async def slow_model(_messages):
            await asyncio.sleep(1)

        self.bound.ainvoke.side_effect = slow_model
        with patch.object(settings, "assistant_timeout_seconds", 0.01):
            self.assertEqual(self.ask().status_code, 504)
        self.model._client.aclose.assert_awaited_once()

    def test_programming_errors_are_not_mapped_to_503(self):
        for error in (ValueError("programming bug"), TypeError("programming bug")):
            with self.subTest(error=error):
                self.bound.ainvoke.side_effect = error
                with self.assertRaises(type(error)) as raised:
                    self.ask()
                self.assertIs(raised.exception, error)

    def test_invalid_model_arguments_are_mapped_to_503(self):
        self.bound.ainvoke.return_value.tool_calls[0]["args"]["batch_id"] = -1
        response = self.ask()
        self.assertEqual(response.status_code, 503)
        self.read.assert_not_awaited()

    def test_route_registered_and_schema_has_auth(self):
        from src.main import app

        with patch.object(settings, "gigachat_auth_key", None):
            schema = app.openapi()
        operation = schema["paths"]["/api/v1/assistant/ask"]["post"]
        self.assertIn("security", operation)

    def test_search_result_is_serialized_and_all_tools_are_bound(self):
        self.bound.ainvoke.return_value = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "find_batches",
                    "args": {"batch_number": 41, "limit": 1},
                    "id": "find-call",
                    "type": "tool_call",
                }
            ],
        )
        response = self.ask({"question": "Найди партию №41"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "needs_clarification")
        self.assertEqual(data["search"]["total"], 2)
        self.assertEqual(data["search"]["items"][0]["batch_date"], "2026-11-10")
        self.assertIsNone(data["data"])
        self.assertEqual(data["tools_called"], ["find_batches"])
        self.assertEqual(
            {tool.name for tool in self.model.bind_tools.call_args.args[0]},
            {
                "get_batch_statistics",
                "find_batches",
                "compare_batches",
                "get_dashboard",
                "count_aggregated_on",
            },
        )

    def test_count_open_batches_does_not_read_a_page(self):
        self.bound.ainvoke.return_value = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "find_batches",
                    "args": {
                        "work_center_id": 7,
                        "is_closed": False,
                        "date_from": "2026-11-09",
                        "date_to": "2026-11-10",
                        "shift": "1",
                        "count_only": True,
                    },
                    "id": "count-batches",
                    "type": "tool_call",
                }
            ],
        )
        response = self.ask({"question": "Сколько открытых партий в цехе с ID 7?"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"], "Партий по заданным фильтрам: 0.")
        self.search_read.assert_not_awaited()
        self.search_count.assert_awaited_once()
        filters = self.search_count.await_args.kwargs["filters"]
        self.assertEqual(filters.work_center_id, 7)
        self.assertIs(filters.is_closed, False)
        self.assertEqual(filters.shift, "1")
        self.assertEqual(filters.date_from, date(2026, 11, 9))
        self.assertEqual(filters.date_to, date(2026, 11, 10))

    def test_question_with_work_center_name_gets_id_hint_without_tool_calls(self):
        self.bound.ainvoke.return_value = AIMessage(content="NEED_WORK_CENTER_ID")
        response = self.ask(
            {"question": "Сколько изделий агрегировали вчера в цехе Сборка?"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tools_called"], [])
        self.assertEqual(response.json()["status"], "insufficient_data")
        self.assertEqual(
            response.json()["answer"],
            "Укажите внутренний ID цеха, например «цех с ID 2».",
        )

    def test_off_topic_question_gets_fixed_reply_without_tool_calls(self):
        self.bound.ainvoke.return_value = AIMessage(content="OUT_OF_SCOPE")
        response = self.ask({"question": "Какая завтра погода?"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "out_of_scope")
        self.assertEqual(
            response.json()["answer"],
            "Я могу помочь с партиями и производственной статистикой.",
        )
        self.assertEqual(response.json()["tools_called"], [])

    def test_aggregation_does_not_use_a_work_center_id_invented_by_the_model(self):
        self.bound.ainvoke.return_value = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "count_aggregated_on",
                    "args": {"day": "yesterday", "work_center_id": 1},
                    "id": "invented-work-center",
                    "type": "tool_call",
                }
            ],
        )
        with patch(
            "src.api.dependencies.assistant.analytics_dashboard_service"
        ) as service_factory:
            for question in (
                "Сколько изделий вчера агрегировали в цехе Сборка?",
                "Сколько изделий из партии с ID 1 вчера агрегировали в цехе Сборка?",
                "Сколько изделий вчера агрегировали в цехе с ID 2?",
            ):
                with self.subTest(question=question):
                    response = self.ask({"question": question})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["tools_called"], [])
                    self.assertIn(
                        "Укажите внутренний ID цеха", response.json()["answer"]
                    )
        service_factory.assert_not_called()

    def test_aggregation_count_uses_the_operation_day(self):
        count = AsyncMock(return_value=7)

        @asynccontextmanager
        async def dashboard_service():
            yield SimpleNamespace(count_aggregated_on=count)

        self.bound.ainvoke.return_value = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "count_aggregated_on",
                    "args": {"day": "2026-09-05"},
                    "id": "aggregation-call",
                    "type": "tool_call",
                }
            ],
        )
        with patch(
            "src.api.dependencies.assistant.analytics_dashboard_service",
            new=dashboard_service,
        ):
            response = self.ask(
                {"question": "Сколько изделий агрегировали 5 сентября 2026 года?"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tools_called"], ["count_aggregated_on"])
        self.assertEqual(
            response.json()["answer"], "05.09.2026 агрегировали 7 изд. по всем цехам."
        )
        count.assert_awaited_once_with(date(2026, 9, 5))

    def test_aggregation_count_passes_both_dates_for_a_range(self):
        count = AsyncMock(return_value=9)

        @asynccontextmanager
        async def dashboard_service():
            yield SimpleNamespace(count_aggregated_between=count)

        self.bound.ainvoke.return_value = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "count_aggregated_on",
                    "args": {"date_from": "2026-09-04", "date_to": "2026-09-06"},
                    "id": "aggregation-range",
                    "type": "tool_call",
                }
            ],
        )
        with patch(
            "src.api.dependencies.assistant.analytics_dashboard_service",
            new=dashboard_service,
        ):
            response = self.ask({"question": "Сколько агрегировали с 4 по 6 сентября?"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["answer"],
            "С 04.09.2026 по 06.09.2026 агрегировали 9 изд. по всем цехам.",
        )
        count.assert_awaited_once_with(date(2026, 9, 4), date(2026, 9, 6))

    def test_aggregation_by_work_center_discloses_unknown_assignments(self):
        count = AsyncMock(side_effect=[(2, 1), (0, 0), WorkCenterNotFoundError(12)])

        @asynccontextmanager
        async def dashboard_service():
            yield SimpleNamespace(count_aggregated_on_by_work_center=count)

        self.bound.ainvoke.return_value = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "count_aggregated_on",
                    "args": {"day": "2026-09-05", "work_center_id": 12},
                    "id": "work-center-count",
                    "type": "tool_call",
                }
            ],
        )
        with patch(
            "src.api.dependencies.assistant.analytics_dashboard_service",
            new=dashboard_service,
        ):
            responses = [
                self.ask({"question": f"Сколько изделий агрегировали {center}?"})
                for center in (
                    "в цехе с внутренним идентификатором 12",
                    "в цехе с ID 12",
                    "по ID цеха 12",
                )
            ]

        for response in responses:
            self.assertEqual(response.status_code, 200)
        partial, exact, missing = [response.json() for response in responses]
        self.assertIn("подтверждено 2", partial["answer"])
        self.assertIn("У 1 изд. за этот день цех неизвестен", partial["answer"])
        self.assertIn("Точный итог по цеху недоступен", partial["answer"])
        self.assertIn("подтверждено 0", exact["answer"])
        self.assertNotIn("недоступен", exact["answer"])
        self.assertEqual(missing["status"], "not_found")
        self.assertEqual(missing["answer"], "Цех с ID 12 не найден.")
        self.assertEqual(count.await_count, 3)
        count.assert_awaited_with(date(2026, 9, 5), work_center_id=12)

    def test_dashboard_validates_dates_before_opening_service(self):
        get_dashboard = AsyncMock(
            return_value=SimpleNamespace(
                summary=SimpleNamespace(aggregated_products=12)
            )
        )
        opened = Mock()

        @asynccontextmanager
        async def dashboard_service():
            opened()
            yield SimpleNamespace(get_dashboard=get_dashboard)

        with patch(
            "src.api.dependencies.assistant.analytics_dashboard_service",
            new=dashboard_service,
        ):
            for start, expected in [("2026-09-05", 200), ("2026-09-06", 503)]:
                with self.subTest(start=start):
                    self.bound.ainvoke.return_value = AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "get_dashboard",
                                "args": {"date_from": start, "date_to": "2026-09-05"},
                                "id": "dashboard-call",
                                "type": "tool_call",
                            }
                        ],
                    )
                    response = self.ask({"question": "Сводка по партиям от 5 сентября"})
                    self.assertEqual(response.status_code, expected)
                    if expected == 200:
                        self.assertEqual(
                            response.json()["tools_called"], ["get_dashboard"]
                        )
                        self.assertIn("12 изд.", response.json()["answer"])

        opened.assert_called_once()
        get_dashboard.assert_awaited_once_with(
            date_from=date(2026, 9, 5),
            date_to=date(2026, 9, 5),
            work_center_id=None,
            shift=None,
        )

    def test_comparison_uses_database_metrics_for_each_requested_batch(self):
        compare = AsyncMock(
            return_value=SimpleNamespace(
                items=[
                    SimpleNamespace(
                        batch_info=SimpleNamespace(id=batch_id),
                        total_products=10,
                        aggregated_products=10 - pending,
                        pending_products=pending,
                        aggregation_percent=(10 - pending) * 10,
                        products_per_hour=1.0,
                    )
                    for batch_id, pending in [(1, 2), (2, 4)]
                ]
            )
        )

        @asynccontextmanager
        async def comparison_service():
            yield SimpleNamespace(compare=compare)

        self.bound.ainvoke.return_value = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "compare_batches",
                    "args": {"batch_ids": [1, 2]},
                    "id": "compare-call",
                    "type": "tool_call",
                }
            ],
        )
        with patch(
            "src.api.dependencies.assistant.batch_comparison_service",
            new=comparison_service,
        ):
            response = self.ask({"question": "Сравни остатки в партиях с ID 1 и 2"})

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "answered")
        self.assertEqual(data["tools_called"], ["compare_batches"])
        first, second = data["answer"].splitlines()
        self.assertIn("ID 1: всего 10 изд., агрегировано 8, осталось 2", first)
        self.assertIn("ID 2: всего 10 изд., агрегировано 6, осталось 4", second)
        compare.assert_awaited_once_with([1, 2])
        self.read.assert_not_awaited()
