"""One format for every error: RFC 9457, with a code that stays the same and the id of the trace."""

import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from runtime.tracing import request_trace

log = logging.getLogger(__name__)

_trace: ContextVar[str] = ContextVar("trace", default="")

CODES = {
    400: "bad_request",
    401: "not_signed_in",
    403: "scope_missing",
    404: "not_found",
    405: "method_not_allowed",
    409: "wrong_state",
    413: "too_large",
    421: "elsewhere",
    422: "invalid",
    429: "too_many_requests",
    502: "no_answer",
    503: "unavailable",
}


class Refused(Exception):
    """The request cannot be carried out, and nothing has changed."""

    def __init__(
        self, status: int, reason: str, code: str | None = None, retry_after: int | None = None
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.code = code or CODES[status]
        self.retry_after = 5 if retry_after is None and status == 503 else retry_after


def problem(status: int, detail: str, code: str, headers: dict[str, str]) -> JSONResponse:
    content = {
        "type": "about:blank",
        "title": code.replace("_", " ").capitalize(),
        "status": status,
        "detail": detail,
        "code": code,
        "trace_id": _trace.get(),
    }
    return JSONResponse(content, status, headers, media_type="application/problem+json")


def add_problems(app: FastAPI, name: str, trust_traces: bool) -> None:
    """Answer every error in this format, and give each request a trace."""

    @app.middleware("http")
    async def trace(request: Request, answer: Callable[[Request], Awaitable[Response]]) -> Response:
        # A caller from outside does not choose what its trace is called.
        given = request.headers.get("traceparent") if trust_traces else None
        with request_trace(name, given) as trace_id:
            _trace.set(trace_id)
            try:
                return await answer(request)
            except Exception:
                log.exception("request failed, trace %s", trace_id)
                return problem(500, "something went wrong here", "internal_error", {})

    @app.exception_handler(Refused)
    def refused(_: Request, error: Refused) -> JSONResponse:
        headers = {}
        if error.retry_after is not None:
            headers["Retry-After"] = str(error.retry_after)
        if error.status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        return problem(error.status, str(error), error.code, headers)

    @app.exception_handler(HTTPException)
    def http_error(_: Request, error: HTTPException) -> JSONResponse:
        code = CODES.get(error.status_code, "error")
        return problem(error.status_code, str(error.detail), code, dict(error.headers or {}))

    @app.exception_handler(RequestValidationError)
    def invalid(_: Request, error: RequestValidationError) -> JSONResponse:
        # What was sent stays out of the answer, and out of any log it ends up in.
        said = [f"{'.'.join(map(str, e['loc'][1:]))}: {e['msg']}" for e in error.errors()]
        return problem(422, "; ".join(said), CODES[422], {})
