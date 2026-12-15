"""Global exception handlers producing the standard error envelope."""

import logging
import math
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from run_agentic.api.schemas import ErrorBody, ErrorDetail, ErrorResponse
from run_agentic.core.context import CORRELATION_ID_HEADER, get_correlation_id, new_correlation_id
from run_agentic.domain import errors as domain_errors
from run_agentic.domain.errors import AgentTimeoutError, RunAgenticError

logger = logging.getLogger(__name__)

_DOMAIN_STATUS: dict[type[RunAgenticError], int] = {
    AgentTimeoutError: HTTPStatus.GATEWAY_TIMEOUT,
    domain_errors.PayloadTooLargeError: HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
    domain_errors.InvalidAgentConfigurationError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.UnsupportedRuntimeError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.UnsupportedRoleError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.HandlerNotRegisteredError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.InvalidQueryError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.OrchestrationUnavailableError: HTTPStatus.SERVICE_UNAVAILABLE,
    # M6 delegation
    domain_errors.AgentDisabledError: HTTPStatus.CONFLICT,
    domain_errors.DelegateNotPermittedError: HTTPStatus.FORBIDDEN,
    domain_errors.DelegateNotExecutableError: HTTPStatus.CONFLICT,
    domain_errors.DelegateDisabledError: HTTPStatus.CONFLICT,
    domain_errors.DelegateInputInvalidError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.DelegationLimitExceededError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.IdempotencyKeyReusedError: HTTPStatus.CONFLICT,
    domain_errors.ResumeNotReadyError: HTTPStatus.CONFLICT,
    domain_errors.ResumeInProgressError: HTTPStatus.CONFLICT,
    domain_errors.ResumeBlockedError: HTTPStatus.CONFLICT,
    domain_errors.RunAlreadyCompletedError: HTTPStatus.CONFLICT,
    domain_errors.RunNotResumableError: HTTPStatus.CONFLICT,
    domain_errors.AgentInputInvalidError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.AgentNotFoundError: HTTPStatus.NOT_FOUND,
    domain_errors.AgentVersionNotFoundError: HTTPStatus.NOT_FOUND,
    domain_errors.AgentKeyConflictError: HTTPStatus.CONFLICT,
    domain_errors.AgentIdConflictError: HTTPStatus.CONFLICT,
    domain_errors.VersionConflictError: HTTPStatus.CONFLICT,
    domain_errors.DraftAlreadyExistsError: HTTPStatus.CONFLICT,
    domain_errors.VersionImmutableError: HTTPStatus.CONFLICT,
    domain_errors.InvalidStateTransitionError: HTTPStatus.CONFLICT,
    domain_errors.AgentArchivedError: HTTPStatus.CONFLICT,
    domain_errors.AgentNotExecutableError: HTTPStatus.CONFLICT,
    domain_errors.VersionNotExecutableError: HTTPStatus.CONFLICT,
    # M3: three distinct write-failure outcomes (revision conflict above, aborted, unknown commit)
    domain_errors.TransactionAbortedError: HTTPStatus.CONFLICT,
    domain_errors.CommitOutcomeUnknownError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.PersistenceUnavailableError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.ExecutionHistoryCapacityError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.ServiceNotReadyError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.ExecutionNotFoundError: HTTPStatus.NOT_FOUND,
    # M4 LLM gateway (specification 004, error matrix). Upstream failures are not the client's
    # fault: provider credentials, quota, rate limits and outages are 503; a provider answer that
    # cannot be used is 502; a refusal or an input the model cannot take is 422.
    domain_errors.LlmRefusedError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.LlmContentFilteredError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.LlmInputTooLargeError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.LlmBudgetExceededError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.LlmRouteNotAllowedError: HTTPStatus.CONFLICT,
    domain_errors.LlmOutputIncompleteError: HTTPStatus.BAD_GATEWAY,
    domain_errors.LlmRequestRejectedError: HTTPStatus.BAD_GATEWAY,
    domain_errors.LlmOutcomeUnknownError: HTTPStatus.BAD_GATEWAY,
    domain_errors.LlmProviderAuthError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.LlmProviderNotConfiguredError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.LlmRateLimitedError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.LlmQuotaExhaustedError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.LlmProviderUnavailableError: HTTPStatus.SERVICE_UNAVAILABLE,
    # M5 prompt registry
    domain_errors.PromptNotFoundError: HTTPStatus.NOT_FOUND,
    domain_errors.PromptVersionNotFoundError: HTTPStatus.NOT_FOUND,
    domain_errors.PromptKeyConflictError: HTTPStatus.CONFLICT,
    domain_errors.PromptIdConflictError: HTTPStatus.CONFLICT,
    domain_errors.PromptArchivedError: HTTPStatus.CONFLICT,
    domain_errors.InvalidPromptConfigurationError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.PromptVariableInvalidError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.PromptRenderTooLargeError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.PromptRegistryUnavailableError: HTTPStatus.SERVICE_UNAVAILABLE,
    # M5 tool registry (invocation errors reach HTTP through executions from Phase 5)
    domain_errors.ToolNotFoundError: HTTPStatus.NOT_FOUND,
    domain_errors.ToolVersionNotFoundError: HTTPStatus.NOT_FOUND,
    domain_errors.ToolKeyConflictError: HTTPStatus.CONFLICT,
    domain_errors.ToolIdConflictError: HTTPStatus.CONFLICT,
    domain_errors.ToolArchivedError: HTTPStatus.CONFLICT,
    domain_errors.InvalidToolConfigurationError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.ToolRegistryUnavailableError: HTTPStatus.SERVICE_UNAVAILABLE,
    # Raised by a tool call that the agent handler did not catch (M5 Phase 5).
    domain_errors.ToolNotPermittedError: HTTPStatus.FORBIDDEN,
    domain_errors.ToolApprovalRequiredError: HTTPStatus.FORBIDDEN,
    domain_errors.ToolKindDisabledError: HTTPStatus.CONFLICT,
    domain_errors.ToolInputInvalidError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.ToolLimitExceededError: HTTPStatus.UNPROCESSABLE_ENTITY,
    domain_errors.ToolOutputInvalidError: HTTPStatus.BAD_GATEWAY,
    domain_errors.ToolOutcomeUnknownError: HTTPStatus.BAD_GATEWAY,
    domain_errors.ToolUnavailableError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.ToolTimeoutError: HTTPStatus.GATEWAY_TIMEOUT,
    domain_errors.ToolConnectionUnavailableError: HTTPStatus.SERVICE_UNAVAILABLE,
    domain_errors.ToolRejectedError: HTTPStatus.BAD_GATEWAY,
    domain_errors.ToolSchemaChangedError: HTTPStatus.CONFLICT,
    # AgentOutputInvalidError, AgentExecutionError, PersistenceError, ExecutionIdConflictError
    # and unmapped errors fall back to 500.
}
_HTTP_CODES = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    413: "PAYLOAD_TOO_LARGE",
}
_MAX_LOC_ITEM_LENGTH = 100
_MAX_ERROR_DETAILS = 50  # bounds response size when a request has very many problems


def _correlation_id(request: Request) -> str:
    return (
        getattr(request.state, "correlation_id", None)
        or get_correlation_id()
        or new_correlation_id()
    )


def error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    details: list[ErrorDetail] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build the standard error envelope, always including the correlation ID header."""
    correlation_id = _correlation_id(request)
    body = ErrorResponse(
        error=ErrorBody(code=code, message=message, correlation_id=correlation_id, details=details)
    )
    response_headers = {**(headers or {}), CORRELATION_ID_HEADER: correlation_id}
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(mode="json", exclude_none=True),
        headers=response_headers,
    )


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)  # noqa: S101 - type narrowing for handler
    # Only loc/msg/type are exposed. Pydantic's "input" and "ctx" can contain submitted values.
    details = [
        ErrorDetail(
            loc=[
                item if isinstance(item, int) else str(item)[:_MAX_LOC_ITEM_LENGTH]
                for item in error["loc"]
            ],
            msg=str(error["msg"]),
            type=str(error["type"]),
        )
        for error in exc.errors()[:_MAX_ERROR_DETAILS]
    ]
    return error_response(
        request,
        status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
        code="VALIDATION_ERROR",
        message="Request validation failed.",
        details=details,
    )


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)  # noqa: S101 - type narrowing for handler
    phrase = HTTPStatus(exc.status_code).phrase if exc.status_code in HTTPStatus else "HTTP error"
    return error_response(
        request,
        status_code=exc.status_code,
        code=_HTTP_CODES.get(exc.status_code, f"HTTP_{exc.status_code}"),
        message=exc.detail if isinstance(exc.detail, str) and exc.detail else phrase,
        headers=dict(exc.headers) if exc.headers else None,
    )


async def _handle_domain_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RunAgenticError)  # noqa: S101 - type narrowing for handler
    status_code = _DOMAIN_STATUS.get(type(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
    details = [
        ErrorDetail(loc=list(i.loc), msg=i.msg, type=i.type)
        for i in exc.details[:_MAX_ERROR_DETAILS]
    ] or None
    headers = None
    if isinstance(exc, domain_errors.LlmRateLimitedError) and exc.retry_after_seconds is not None:
        headers = {"Retry-After": str(max(1, math.ceil(exc.retry_after_seconds)))}
    if isinstance(exc, domain_errors.ResumeError) and exc.execution_id is not None:
        headers = {"X-Execution-ID": exc.execution_id}
    return error_response(
        request,
        status_code=status_code,
        code=exc.code,
        message=exc.message,
        details=details,
        headers=headers,
    )


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    # Runs outside CorrelationIdMiddleware, so the ID is passed explicitly. The traceback is
    # logged only at DEBUG because exception messages may contain sensitive content.
    logger.error(
        "unhandled exception",
        extra={"correlation_id": _correlation_id(request), "error_type": type(exc).__name__},
        exc_info=logger.isEnabledFor(logging.DEBUG),
    )
    return error_response(
        request,
        status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
        code="INTERNAL_ERROR",
        message="An internal error occurred.",
    )


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(RunAgenticError, _handle_domain_error)
    app.add_exception_handler(Exception, _handle_unexpected_error)
