"""One JSON shape for every error (DESIGN.md section 4.4).

    {"error": "<code>", "message": "...", "request_id": "...", "details": {...}}

`error` is a fixed code for programs, `message` is for people, `details` depends on the code.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from http import HTTPStatus

import asyncpg
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy import exc as db
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

# The whole request gets this long in the app, then 503. nginx waits 5 s, so the client gets
# our 503 and not nginx's 504 (DESIGN.md section 2.3).
REQUEST_DEADLINE = 3.0

# Postgres can't be reached or is too slow: a timed-out statement (OperationalError), a broken
# connection (InterfaceError), no free connection in the pool (TimeoutError), a connection that
# can't be opened (OSError), or one that Postgres is just closing (InternalError). Other database
# errors are bugs and stay 500.
DATABASE_UNAVAILABLE = (
    db.OperationalError,
    db.InterfaceError,
    db.InternalError,
    db.TimeoutError,
    OSError,
    # While a connection is being opened, asyncpg's own errors come through as they are:
    asyncpg.OperatorInterventionError,  # Postgres is starting or shutting down
    asyncpg.InsufficientResourcesError,  # it has too many connections
    asyncpg.PostgresConnectionError,  # the connection broke
)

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


def unavailable_response(request: Request) -> JSONResponse:
    return error_response(
        request, 503, "unavailable", "Try again shortly", headers={"Retry-After": "1"}
    )


async def handle_unavailable(request: Request, exc: Exception) -> Response:
    # Fail closed: limits are a guarantee, so nothing is served without Redis or Postgres
    # (DESIGN.md 2.1). Only the error's type is logged; its text can hold connection details.
    log.warning("dependency unavailable: %s", type(exc).__name__)
    return unavailable_response(request)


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


class Deadline:
    """Gives the whole request REQUEST_DEADLINE seconds, then answers 503 unavailable.

    A plain ASGI middleware, so the time limit cancels the route itself, not just the wait for
    it. The usage write catches that and finishes its retry (app/usage.py), so a request that
    may have been counted never gets "unavailable", which means "not counted".

    Once an answer has started, it is allowed to finish: cutting it off would break it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            async with asyncio.timeout(REQUEST_DEADLINE) as deadline:

                async def send_and_disarm(message: Message) -> None:
                    if message["type"] == "http.response.start" and not deadline.expired():
                        deadline.reschedule(None)
                    await send(message)

                await self.app(scope, receive, send_and_disarm)
        except TimeoutError:
            log.warning("request ran out of time")
            await unavailable_response(Request(scope))(scope, receive, send)


def install_error_handling(app: FastAPI) -> None:
    # The middleware added last runs first: add_request_id wraps Deadline, so a 503 from
    # Deadline still has its X-Request-ID.
    app.add_middleware(Deadline)
    app.middleware("http")(add_request_id)
    app.add_exception_handler(ApiError, handle_api_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, handle_framework_error)
    for unavailable in (RedisError, *DATABASE_UNAVAILABLE):
        app.add_exception_handler(unavailable, handle_unavailable)
    app.add_exception_handler(Exception, handle_unexpected_error)
