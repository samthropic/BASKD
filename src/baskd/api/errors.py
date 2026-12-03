"""One error envelope for every failure the API can report.

Every non-2xx response has the body::

    {"error": {"code": "<stable_snake_case>", "message": "<human readable>",
               "retryable": false, "details": [...]}}

``retryable`` says whether repeating the identical request may succeed. ``details`` is only
present for validation errors and lists ``loc``/``msg``/``type`` per problem, without echoing
the submitted input back.

A failed step of the HW3 workflow adds ``failed_step`` and ``completed`` (the steps that
finished, with the ids of what they made) to the same envelope.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from baskd.api.request_log import REQUEST_ID_HEADER, log_failure, request_id_of
from baskd.errors import (
    CalendarError,
    CallerNotAuthenticated,
    ConnectFlowRejected,
    ConnectionsUnavailable,
    EventNotFound,
    InvalidRequest,
    ProviderAuthError,
    ProviderError,
    ProviderNotConnected,
    ProviderReconnectRequired,
    ProviderUnavailable,
    SessionRequired,
)
from baskd.workflow.meeting_prep import WorkflowStepFailed

#: Which HTTP status each domain error maps to. Most specific first; the base class last.
STATUS_BY_ERROR: dict[type[CalendarError], int] = {
    EventNotFound: status.HTTP_404_NOT_FOUND,
    InvalidRequest: status.HTTP_400_BAD_REQUEST,
    ProviderUnavailable: status.HTTP_503_SERVICE_UNAVAILABLE,
    ProviderAuthError: status.HTTP_403_FORBIDDEN,
    ProviderError: status.HTTP_502_BAD_GATEWAY,
    CallerNotAuthenticated: status.HTTP_401_UNAUTHORIZED,
    SessionRequired: status.HTTP_403_FORBIDDEN,
    # Not 403: the caller is allowed; their account is just not linked (or no longer is).
    ProviderNotConnected: status.HTTP_409_CONFLICT,
    ProviderReconnectRequired: status.HTTP_409_CONFLICT,
    ConnectFlowRejected: status.HTTP_400_BAD_REQUEST,
    ConnectionsUnavailable: status.HTTP_501_NOT_IMPLEMENTED,
    CalendarError: status.HTTP_500_INTERNAL_SERVER_ERROR,
}

RETRY_AFTER_SECONDS = "5"


class ValidationDetail(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class ErrorBody(BaseModel):
    code: str
    message: str
    retryable: bool
    details: list[ValidationDetail] | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody


class CompletedStep(BaseModel):
    step: str
    id: str
    reused: bool


class WorkflowErrorBody(ErrorBody):
    failed_step: str | None = None
    completed: list[CompletedStep] | None = None


class WorkflowErrorResponse(BaseModel):
    """The envelope of ``/workflows`` routes. Validation errors have no step fields."""

    error: WorkflowErrorBody


def error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: Sequence[ValidationDetail] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    body = ErrorResponse(
        error=ErrorBody(
            code=code,
            message=message,
            retryable=retryable,
            details=list(details) if details else None,
        )
    )
    return JSONResponse(
        status_code=status_code, content=body.model_dump(exclude_none=True), headers=headers
    )


def status_for(exc: CalendarError) -> int:
    for klass, status_code in STATUS_BY_ERROR.items():
        if isinstance(exc, klass):
            return status_code
    return status.HTTP_500_INTERNAL_SERVER_ERROR  # pragma: no cover


def _validation_details(errors: Sequence[Any]) -> list[ValidationDetail]:
    return [
        ValidationDetail(
            loc=[part for part in err.get("loc", ()) if isinstance(part, str | int)],
            msg=str(err.get("msg", "")),
            type=str(err.get("type", "")),
        )
        for err in errors
    ]


def register_error_handlers(app: FastAPI) -> None:
    """Attach the handlers to ``app``. Called once from :func:`baskd.app.create_app`."""

    @app.exception_handler(CalendarError)
    async def handle_calendar_error(request: Request, exc: CalendarError) -> JSONResponse:
        status_code = status_for(exc)
        log_failure(
            request,
            status=status_code,
            error=exc.code,
            category=exc.category,
            retryable=exc.retryable,
        )
        headers = (
            {"Retry-After": RETRY_AFTER_SECONDS}
            if status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            else None
        )
        return error_response(
            status_code, exc.code, exc.message, retryable=exc.retryable, headers=headers
        )

    @app.exception_handler(WorkflowStepFailed)
    async def handle_workflow_step(request: Request, exc: WorkflowStepFailed) -> JSONResponse:
        error = exc.error
        status_code = status_for(error)
        # Once a step has written something, resending the same body would create a second
        # event: the request is no longer safe to retry as-is, even when the failure itself
        # is transient. The caller resumes with the event id from `completed` instead.
        resume = bool(exc.completed)
        retryable = error.retryable and not resume
        message = error.message
        if resume:
            message += (
                ". Earlier steps already ran: resend with the event_id from `completed` to "
                "resume; resending the request unchanged would create a second event."
            )
        log_failure(
            request,
            status=status_code,
            error=error.code,
            category=error.category,
            retryable=retryable,
            failed_step=exc.step,
        )
        body = WorkflowErrorResponse(
            error=WorkflowErrorBody(
                code=error.code,
                message=message,
                retryable=retryable,
                failed_step=exc.step,
                completed=[
                    CompletedStep(step=done.step, id=done.id, reused=done.reused)
                    for done in exc.completed
                ],
            )
        )
        headers = (
            {"Retry-After": RETRY_AFTER_SECONDS}
            if status_code == status.HTTP_503_SERVICE_UNAVAILABLE and retryable
            else None
        )
        return JSONResponse(
            status_code=status_code, content=body.model_dump(exclude_none=True), headers=headers
        )

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _validation_failed(request, exc.errors())

    @app.exception_handler(ValidationError)
    async def handle_model_validation(request: Request, exc: ValidationError) -> JSONResponse:
        return _validation_failed(request, exc.errors())

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        log_failure(
            request,
            status=exc.status_code,
            error="http_error",
            category="not_found" if exc.status_code == 404 else "invalid_input",
            retryable=False,
        )
        message = exc.detail if isinstance(exc.detail, str) else "HTTP error"
        return error_response(exc.status_code, "http_error", message, headers=exc.headers)

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        # A bug. The request-log middleware already wrote its line with the traceback. This
        # handler runs outside the middleware stack, so it must add the request id itself.
        request_id = request_id_of(request)
        return error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "internal_error",
            "Internal server error",
            headers={REQUEST_ID_HEADER: request_id} if request_id else None,
        )


def _is_malformed_json(errors: Sequence[Any]) -> bool:
    """True when the body is not JSON at all (as opposed to JSON that fails the schema)."""
    return any(err.get("type") == "json_invalid" for err in errors)


def _validation_failed(request: Request, errors: Sequence[Any]) -> JSONResponse:
    # Malformed JSON is 400; schema / type failures on otherwise valid JSON stay 422.
    status_code = (
        status.HTTP_400_BAD_REQUEST
        if _is_malformed_json(errors)
        else status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    log_failure(
        request,
        status=status_code,
        error="invalid_input",
        category="invalid_input",
        retryable=False,
    )
    return error_response(
        status_code,
        "invalid_input",
        "Request validation failed",
        details=_validation_details(errors),
    )


def documented_errors(*status_codes: int) -> dict[int | str, dict[str, Any]]:
    """``responses=`` entry for route decorators so the envelope shows up in OpenAPI."""
    return {code: {"model": ErrorResponse} for code in status_codes}
