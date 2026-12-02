import hashlib
import json
import logging
import unicodedata
from collections.abc import Awaitable
from datetime import date
from typing import cast

from pydantic import ValidationError
from redis.asyncio import Redis

from src.application.dto.assistant import AssistantResult

logger = logging.getLogger(__name__)
ANSWER_TTL_SECONDS = 600

# Publish and release together, only while this request still owns the lease.
FINISH_FILL = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
    return 0
end
if ARGV[2] ~= '' then
    redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
end
return redis.call('DEL', KEYS[1])
"""


def build_assistant_cache_key(
    question: str,
    *,
    scope: str,
    local_date: date,
    timezone: str,
    model: str,
    prompt_version: str,
    tool_schema_version: str,
) -> str:
    normalized = unicodedata.normalize("NFC", question.strip())
    question_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    parts = [
        scope,
        local_date.isoformat(),
        timezone,
        model,
        prompt_version,
        tool_schema_version,
        question_hash,
    ]
    digest = hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()
    return f"assistant:response:v1:{{{digest}}}"


class AssistantCache:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def get(self, key: str) -> AssistantResult | None:
        raw = await self.redis.get(key)
        if raw is None:
            return None
        try:
            result = AssistantResult.model_validate_json(raw)
        except ValidationError:
            logger.warning("Ignoring invalid assistant cache entry")
            return None
        if result.status == "answered" and result.as_of is not None:
            return result
        return None

    async def try_acquire(self, key: str, owner: str, *, lease_ms: int) -> bool:
        return bool(await self.redis.set(f"{key}:fill", owner, nx=True, px=lease_ms))

    async def finish(
        self, key: str, owner: str, result: AssistantResult | None
    ) -> None:
        payload = ""
        if result is not None and result.status == "answered":
            payload = result.model_dump_json()
        await cast(
            Awaitable[int],
            self.redis.eval(
                FINISH_FILL,
                2,
                f"{key}:fill",
                key,
                owner,
                payload,
                str(ANSWER_TTL_SECONDS),
            ),
        )
