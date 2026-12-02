from fastapi import APIRouter

from src.api.dependencies.assistant import AssistantClientDep, answer_assistant
from src.api.v1.schemas.assistant import AssistantAskRequest, AssistantAskResponse

router = APIRouter(prefix="/assistant", tags=["assistant"])


@router.post("/ask", response_model=AssistantAskResponse)
async def ask_assistant(
    payload: AssistantAskRequest,
    client_id: AssistantClientDep,
) -> AssistantAskResponse:
    result = await answer_assistant(payload.question, client_id)
    return AssistantAskResponse.model_validate(result)
