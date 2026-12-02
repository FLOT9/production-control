import asyncio
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException, Request, Security
from fastapi.security import APIKeyHeader
from redis.exceptions import RedisError

from src.application.ai.assistant_service import (
    ASSISTANT_PROMPT_VERSION,
    AssistantService,
)
from src.application.ai.exceptions import (
    AssistantNotConfiguredError,
    AssistantTimeoutError,
)
from src.application.ai.schemas import ASSISTANT_TOOL_SCHEMA_VERSION
from src.application.ai.tools import (
    create_aggregation_day_tool,
    create_compare_batches_tool,
    create_dashboard_tool,
    create_find_batches_tool,
    create_statistics_tool,
)
from src.application.dto.assistant import AssistantResult
from src.core.assistant_dependencies import (
    analytics_dashboard_service,
    batch_analytics_service,
    batch_comparison_service,
    batch_search_service,
)
from src.core.config import settings
from src.integrations.llm.adapter import LangChainModelAdapter
from src.integrations.llm.factory import gigachat_model
from src.storage.assistant_cache import AssistantCache, build_assistant_cache_key
from src.storage.rate_limiter import RateLimit, RedisRateLimiter
from src.storage.redis import redis_client

logger = logging.getLogger(__name__)
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
assistant_rate_limiter = RedisRateLimiter(redis_client, window_seconds=60)
assistant_cache = AssistantCache(redis_client)
cache_cleanup_tasks: set[asyncio.Task[None]] = set()


async def verify_assistant_key(
    request: Request,
    api_key: Annotated[str | None, Security(api_key_header)],
) -> str:
    if (
        settings.assistant_local_enabled
        and request.client is not None
        and request.client.host in {"127.0.0.1", "::1"}
        and request.url.hostname in {"127.0.0.1", "localhost", "::1"}
    ):
        return "local"
    expected = settings.assistant_api_key
    if expected is None or not expected.get_secret_value():
        raise AssistantNotConfiguredError()
    if api_key is None or not secrets.compare_digest(
        api_key.encode(), expected.get_secret_value().encode()
    ):
        raise HTTPException(401, "Неверный ключ")
    return "default-client"


async def enforce_assistant_quota(
    client_id: Annotated[str, Depends(verify_assistant_key)],
) -> str:
    if not settings.rate_limit_enabled:
        return client_id
    try:
        decision = await assistant_rate_limiter.check_sliding(
            client_id, RateLimit("assistant", 20)
        )
    except RedisError as error:
        logger.warning("Assistant rate limiter Redis is unavailable", exc_info=True)
        raise HTTPException(503, "Лимитер ассистента временно недоступен") from error
    if not decision.allowed:
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "message": "Слишком много запросов"},
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )
    return client_id


@asynccontextmanager
async def open_assistant_service() -> AsyncIterator[AssistantService]:
    async with gigachat_model(settings) as model:
        tools = [
            create_statistics_tool(batch_analytics_service),
            create_find_batches_tool(batch_search_service),
            create_compare_batches_tool(batch_comparison_service),
            create_dashboard_tool(analytics_dashboard_service),
            create_aggregation_day_tool(analytics_dashboard_service),
        ]
        yield AssistantService(
            LangChainModelAdapter(model, tools),
            tools,
            timeout_seconds=settings.assistant_timeout_seconds,
        )


AssistantClientDep = Annotated[str, Depends(enforce_assistant_quota)]


async def _answer_fresh(question: str, *, now: datetime) -> AssistantResult:
    async with open_assistant_service() as service:
        result = await service.ask(question, now=now)
    return result.model_copy(update={"as_of": datetime.now(UTC)})


async def _finish_cache_fill(
    key: str, owner: str, result: AssistantResult | None = None
) -> None:
    try:
        await assistant_cache.finish(key, owner, result)
    except RedisError:
        logger.warning("Cannot finish assistant cache fill", exc_info=True)


def _start_cache_cleanup(
    key: str, owner: str, result: AssistantResult | None = None
) -> asyncio.Task[None]:
    # Keep the task alive even if the request has already timed out.
    task = asyncio.create_task(_finish_cache_fill(key, owner, result))
    cache_cleanup_tasks.add(task)
    task.add_done_callback(cache_cleanup_tasks.discard)
    return task


async def answer_assistant(question: str, client_id: str) -> AssistantResult:
    now = datetime.now(UTC)
    timezone = settings.production_timezone
    key = build_assistant_cache_key(
        question,
        scope=client_id,
        local_date=now.astimezone(ZoneInfo(timezone)).date(),
        timezone=timezone,
        model=settings.gigachat_model,
        prompt_version=ASSISTANT_PROMPT_VERSION,
        tool_schema_version=ASSISTANT_TOOL_SCHEMA_VERSION,
    )
    owner = uuid4().hex
    lease_ms = (settings.assistant_timeout_seconds + 5) * 1000
    may_own_lease = False
    result = None

    try:
        async with asyncio.timeout(settings.assistant_timeout_seconds):
            try:
                try:
                    while True:
                        cached = await assistant_cache.get(key)
                        if cached is not None:
                            return cached.model_copy(update={"cached": True})
                        # Redis may store the lease even if the reply is lost.
                        may_own_lease = True
                        if await assistant_cache.try_acquire(
                            key, owner, lease_ms=lease_ms
                        ):
                            break
                        may_own_lease = False
                        await asyncio.sleep(0.1)
                except RedisError:
                    logger.warning("Assistant cache is unavailable", exc_info=True)
                    if may_own_lease:
                        await _finish_cache_fill(key, owner)
                        may_own_lease = False
                    return await _answer_fresh(question, now=now)

                # Another request may have published between GET and SET NX.
                try:
                    cached = await assistant_cache.get(key)
                except RedisError:
                    logger.warning("Cannot recheck assistant cache", exc_info=True)
                    cached = None
                if cached is not None:
                    return cached.model_copy(update={"cached": True})
                result = await _answer_fresh(question, now=now)
                return result
            except asyncio.CancelledError:
                if may_own_lease:
                    _start_cache_cleanup(key, owner)
                    may_own_lease = False
                raise
            finally:
                if may_own_lease:
                    await asyncio.shield(_start_cache_cleanup(key, owner, result))
    except TimeoutError as error:
        raise AssistantTimeoutError() from error
