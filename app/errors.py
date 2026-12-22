"""One JSON shape for every error (DESIGN.md section 4.4).

    {"error": "<code>", "message": "...", "request_id": "...", "details": {...}}

`error` is a fixed code for programs, `message` is for people, `details` depends on the code.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from http import HTTPStatus

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger(__name__)

# Codes for errors that FastAPI or Starlette raise themselves (unknown route, wrong method).
FRAMEWORK_CODES = {404: "not_found", 405: "method_not_allowed"}


class ApiError(Exception):
    """Raise this from any route or dependency to answer with the shared error shape."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}
        self.headers = headers or {}


def error_response(
    request: Request,
    status: int,
    code: str,
    message: str,
    details: dict[str, object] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    request_id: str | None = getattr(request.state, "request_id", None)
    body = {"error": code, "message": message, "request_id": request_id, "details": details or {}}
    response = JSONResponse(status_code=status, content=body, headers=headers)
    if request_id is not None:
        response.headers["X-Request-ID"] = request_id
    return response


async def handle_api_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, ApiError)
    return error_response(request, exc.status, exc.code, exc.message, exc.details, exc.headers)


async def handle_validation_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)
    # Only where and what: the raw input is not echoed back, and "ctx" can hold objects
    # that are not JSON.
    problems = [
        {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
        for e in exc.errors()
    ]
    return error_response(
        request, 422, "invalid_request", "The request is not valid", {"problems": problems}
    )


async def handle_framework_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)
    code = FRAMEWORK_CODES.get(exc.status_code, "http_error")
    message = HTTPStatus(exc.status_code).phrase
    return error_response(request, exc.status_code, code, message, headers=exc.headers)


async def handle_redis_error(request: Request, exc: Exception) -> Response:
    # Fail closed: limits are a guarantee, so nothing is served without them (DESIGN.md 2.1).
    log.warning("redis error: %s", type(exc).__name__)
    return error_response(
        request, 503, "unavailable", "Try again shortly", headers={"Retry-After": "1"}
    )


async def handle_unexpected_error(request: Request, exc: Exception) -> Response:
    # The details go to the log only; the client never sees an exception's text.
    log.exception("unhandled error", exc_info=exc)
    return error_response(request, 500, "internal_error", "Something went wrong on our side")


async def add_request_id(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Give every request a new id, made here and never taken from the client (DESIGN.md 2.1)."""
    request_id = str(uuid.uuid4())
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


def install_error_handling(app: FastAPI) -> None:
    app.middleware("http")(add_request_id)
    app.add_exception_handler(ApiError, handle_api_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, handle_framework_error)
    app.add_exception_handler(RedisError, handle_redis_error)
    app.add_exception_handler(Exception, handle_unexpected_error)
