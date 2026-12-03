from time import perf_counter
from uuid import uuid4

from fastapi import APIRouter, Request, Response
from loguru import logger

from src.api.dependencies.assistant import AssistantClientDep, answer_assistant
from src.api.v1.schemas.assistant import AssistantAskRequest, AssistantAskResponse
from src.application.ai.exceptions import AssistantTimeoutError

router = APIRouter(prefix="/assistant", tags=["assistant"])


@router.post("/ask", response_model=AssistantAskResponse)
async def ask_assistant(
    payload: AssistantAskRequest,
    client_id: AssistantClientDep,
    request: Request,
    response: Response,
) -> AssistantAskResponse:
    trace_id = uuid4().hex
    request.state.assistant_trace_id = trace_id
    started_at = perf_counter()
    request_log = logger.bind(event="assistant_request", trace_id=trace_id)

    try:
        result = await answer_assistant(payload.question, client_id)
        answer = AssistantAskResponse(**result.model_dump(), trace_id=trace_id)
    except Exception as error:
        request_log.bind(
            duration_ms=round((perf_counter() - started_at) * 1000, 2),
            outcome="timeout" if isinstance(error, AssistantTimeoutError) else "error",
            error_type=type(error).__name__,
        ).warning("Assistant request failed")
        raise

    request_log.bind(
        duration_ms=round((perf_counter() - started_at) * 1000, 2),
        outcome=result.status,
        cached=result.cached,
        executed_tools=[] if result.cached else result.tools_called,
    ).info("Assistant request completed")
    response.headers["X-Trace-ID"] = trace_id
    return answer
