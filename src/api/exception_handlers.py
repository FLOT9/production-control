from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from src.application.ai.exceptions import (
    AssistantDataUnavailableError,
    AssistantNotConfiguredError,
    AssistantTimeoutError,
    InvalidModelResponseError,
    InvalidToolResultError,
    LLMUnavailableError,
)
from src.application.exceptions import (
    ObjectStorageUnavailableError,
    ReportNotFoundError,
    WebhookDeliveryNotFoundError,
    WebhookSubscriptionNotFoundError,
)
from src.domain.exceptions.batch import (
    BatchAlreadyExistsError,
    BatchClosedError,
    BatchComparisonInvalidError,
    BatchHasProductsError,
    BatchInvalidShiftPeriodError,
    BatchNotFoundError,
)
from src.domain.exceptions.product import (
    ProductAlreadyAggregatedError,
    ProductAlreadyExistsError,
    ProductBatchMismatchError,
    ProductNotFoundError,
)
from src.domain.exceptions.work_center import (
    WorkCenterAlreadyExistsError,
    WorkCenterArchivedError,
    WorkCenterHasBatchesError,
    WorkCenterNotFoundError,
)
from src.integrations.webhooks.url_policy import UnsafeWebhookUrlError

ERROR_STATUS_CODES: dict[type[Exception], int] = {
    AssistantNotConfiguredError: status.HTTP_503_SERVICE_UNAVAILABLE,
    LLMUnavailableError: status.HTTP_503_SERVICE_UNAVAILABLE,
    AssistantTimeoutError: status.HTTP_504_GATEWAY_TIMEOUT,
    InvalidModelResponseError: status.HTTP_503_SERVICE_UNAVAILABLE,
    InvalidToolResultError: status.HTTP_503_SERVICE_UNAVAILABLE,
    AssistantDataUnavailableError: status.HTTP_503_SERVICE_UNAVAILABLE,
    UnsafeWebhookUrlError: status.HTTP_422_UNPROCESSABLE_CONTENT,
    WorkCenterAlreadyExistsError: status.HTTP_409_CONFLICT,
    WorkCenterArchivedError: status.HTTP_409_CONFLICT,
    WorkCenterNotFoundError: status.HTTP_404_NOT_FOUND,
    WorkCenterHasBatchesError: status.HTTP_409_CONFLICT,
    BatchAlreadyExistsError: status.HTTP_409_CONFLICT,
    BatchNotFoundError: status.HTTP_404_NOT_FOUND,
    BatchClosedError: status.HTTP_409_CONFLICT,
    BatchComparisonInvalidError: status.HTTP_422_UNPROCESSABLE_CONTENT,
    BatchHasProductsError: status.HTTP_409_CONFLICT,
    BatchInvalidShiftPeriodError: status.HTTP_422_UNPROCESSABLE_CONTENT,
    ProductAlreadyExistsError: status.HTTP_409_CONFLICT,
    ProductAlreadyAggregatedError: status.HTTP_409_CONFLICT,
    ProductBatchMismatchError: status.HTTP_409_CONFLICT,
    ProductNotFoundError: status.HTTP_404_NOT_FOUND,
    ReportNotFoundError: status.HTTP_404_NOT_FOUND,
    ObjectStorageUnavailableError: status.HTTP_503_SERVICE_UNAVAILABLE,
    WebhookSubscriptionNotFoundError: status.HTTP_404_NOT_FOUND,
    WebhookDeliveryNotFoundError: status.HTTP_404_NOT_FOUND,
}


async def domain_error_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    trace_id = getattr(request.state, "assistant_trace_id", None)
    return JSONResponse(
        status_code=ERROR_STATUS_CODES[type(exc)],
        content={"detail": str(exc)},
        headers={"X-Trace-ID": trace_id} if trace_id is not None else None,
    )


def register_exception_handlers(app: FastAPI) -> None:
    for error_type in ERROR_STATUS_CODES:
        app.add_exception_handler(error_type, domain_error_handler)
