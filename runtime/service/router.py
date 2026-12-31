"""The fixed address of an agent. Sends each request to the release it belongs to.

New cases go to the current release. A case stays with the release recorded on it, because another
one may not know the step where it waits. Starts with: python -m runtime.service.router

Sign-in, scopes, rate limits and callbacks are here, so they also cover releases from before them.
Other agents find the card of this one here, and can use it over A2A and MCP.
"""

import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import httpx
import uvicorn
from fastapi import APIRouter, Depends, FastAPI, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from runtime.logs import set_up
from runtime.service import a2a_server, mcp_server
from runtime.service.callbacks import Callbacks
from runtime.service.front import Front
from runtime.service.limits import Limiter, RedisLimiter
from runtime.service.problems import Refused, add_problems
from runtime.service.releases import ADMIN_SCOPE, Releases
from runtime.service.signin import Caller, SignIn
from runtime.service.store import create_tables, open_pool
from runtime.tracing import send_traces

MAX_BODY = 1_000_000


async def _body(request: Request) -> bytes:
    body = b""
    async for part in request.stream():
        body += part
        if len(body) > MAX_BODY:
            raise Refused(413, f"a request may have {MAX_BODY} bytes at most")
    return body


Body = Annotated[bytes, Depends(_body)]


class Address(BaseModel):
    """Where to send callbacks, and what to sign them with."""

    model_config = ConfigDict(extra="forbid")
    url: str
    secret: str = Field(min_length=32)


def create_router(
    releases: Releases,
    callbacks: Callbacks,
    sign_in: SignIn,
    limiter: Limiter,
    public_url: str | None = None,
) -> FastAPI:
    front = Front(releases)
    tools = mcp_server.session_manager(front)
    tasks = a2a_server.dispatcher(front)

    @asynccontextmanager
    async def running(_: FastAPI) -> AsyncIterator[None]:
        async with tools.run():
            yield

    # Its own description would not say what a case takes, so the generated one is served below.
    app = FastAPI(title="router", openapi_url=None, lifespan=running)
    add_problems(app, "request", trust_traces=False)

    def signed_in(authorization: Annotated[str, Header()] = "") -> Caller:
        return sign_in.caller(authorization)

    def counted(caller: Annotated[Caller, Depends(signed_in)]) -> Caller:
        limiter.take(caller.client, releases.api(releases.current())["rate_limit"])
        return caller

    def with_key(idempotency_key: Annotated[str, Header()] = "") -> str:
        if not 0 < len(idempotency_key) <= 255:
            reason = "send an Idempotency-Key, and the same one again if you repeat this request"
            raise Refused(400, reason, "key_missing")
        return idempotency_key

    def admin_only(caller: Annotated[Caller, Depends(signed_in)]) -> None:
        caller.need(ADMIN_SCOPE)

    By = Annotated[Caller, Depends(counted)]
    Key = Annotated[str, Depends(with_key)]

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/cases")
    def start(body: Body, by: By, key: Key) -> Response:
        return front.send_start(by, body, key)

    @app.get("/v1/cases/{case}")
    def get(case: str, by: By) -> Response:
        return front.send_get(by, case)

    @app.get("/v1/cases/{case}/context")
    def known(case: str, by: By) -> Response:
        return front.send_get(by, case, "/context")

    @app.post("/v1/cases/{case}/{action}")
    def act(case: str, action: str, body: Body, by: By, key: Key) -> Response:
        return front.send_action(by, case, action, body, key)

    # For other programs. What the agent takes and gives back is no secret, its cases are.

    @app.get("/openapi.json")
    def description() -> dict[str, Any]:
        return front.about("openapi")

    @app.get("/.well-known/agent-card.json")
    def card(request: Request) -> dict[str, Any]:
        found = {name: v for name, v in front.about("agent_card").items() if name != "x-generated"}
        # The way the caller came leads here again, unless a proxy in between changes it.
        address = (public_url or str(request.base_url)).rstrip("/")
        return found | {
            "supportedInterfaces": [
                {"url": f"{address}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
            ],
            "securitySchemes": {"token": {"httpAuthSecurityScheme": {"scheme": "bearer"}}},
            "securityRequirements": [{"schemes": {"token": {"list": []}}}],
        }

    @app.post("/a2a")
    async def a2a(request: Request, body: Body, by: By) -> Response:
        request.state.caller = by
        return await tasks.handle_requests(Request(request.scope, _again(body)))

    async def mcp(scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        caller = await run_in_threadpool(
            lambda: counted(sign_in.caller(request.headers.get("authorization", "")))
        )
        body = await _body(request)
        request.state.caller = caller
        await tools.handle_request(scope, _again(body), send)

    app.router.routes.append(Route("/mcp", _Endpoint(mcp)))

    admin = APIRouter(prefix="/admin", dependencies=[Depends(admin_only)])

    @admin.get("/cases")
    def unfinished(status: str | None = None) -> dict[str, Any]:
        found = [case for case in releases.cases() if status in (None, case["status"])]
        return {"cases": found}

    @admin.get("/cases/{case}/record")
    def record(case: str) -> Response:
        path = f"/admin/cases/{case}/record"
        return releases.send(lambda: releases.of_any_case(case), "GET", path)

    @admin.get("/audit")
    def audit_log(after: int = 0, case: str | None = None) -> dict[str, Any]:
        return {"events": releases.audit(after, case)}

    @admin.get("/releases")
    def list_releases() -> dict[str, Any]:
        return {"releases": releases.all()}

    @admin.api_route("/releases/{release}/{action}", methods=["GET", "POST"])
    def manage(release: str, action: str, request: Request, body: Body) -> Response:
        if action not in ("lock", "check", "close", "open"):
            raise Refused(404, "there is no such action")
        path = f"/admin/{action}"
        if request.url.query:
            path += f"?{request.url.query}"
        return releases.send(lambda: releases.known(release), request.method, path, body)

    @admin.put("/callbacks/{client}", status_code=204)
    def register(client: str, address: Address) -> None:
        callbacks.register(client, address.url, address.secret)

    @admin.delete("/callbacks/{client}", status_code=204)
    def remove(client: str) -> None:
        callbacks.remove(client)

    @admin.get("/dead-letters")
    def dead_letters() -> dict[str, Any]:
        return {"dead_letters": [*releases.dead(), *callbacks.dead()]}

    @admin.post("/dead-letters/{letter}/replay", status_code=202)
    def replay(letter: str) -> Response:
        kind, _, case = letter.partition("-")
        if kind == "case":
            path = f"/v1/cases/{case}/retry"
            return releases.send(lambda: releases.of_any_case(case), "POST", path)
        callbacks.replay(letter)
        return Response(status_code=202)

    app.include_router(admin)
    return app


class _Endpoint:
    """Starlette hands a class the raw connection, and a function only a request."""

    def __init__(self, serve: ASGIApp) -> None:
        self._serve = serve

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._serve(scope, receive, send)


def _again(body: bytes) -> Receive:
    """The body that was read already, for somebody else who wants to read it."""
    left: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> Message:
        return left.pop() if left else {"type": "http.disconnect"}

    return receive


def _start(environment: dict[str, str]) -> None:
    pool = open_pool(environment["DATABASE_URL"])
    create_tables(pool)
    # A release may close an idle connection just as the next request is sent on it.
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=0)
    # A case runs inside the request.
    http = httpx.Client(timeout=httpx.Timeout(300, connect=5), limits=limits, trust_env=False)
    agent = environment["AGENT"]
    releases = Releases(pool, agent, environment["RELEASE_URL"], http, environment["ADMIN_TOKEN"])
    outside = httpx.Client(timeout=10, trust_env=False)
    callbacks = Callbacks(pool, agent, outside)
    sign_in = SignIn(
        environment["OAUTH_ISSUER"], environment["OAUTH_AUDIENCE"], environment["OAUTH_KEYS_URL"],
        outside,
    )  # fmt: skip
    limiter = RedisLimiter(environment["REDIS_URL"], agent)
    public_url = environment.get("PUBLIC_URL") or None
    app = create_router(releases, callbacks, sign_in, limiter, public_url)
    stopping = threading.Event()
    sender = threading.Thread(target=callbacks.deliver_until, args=[stopping], daemon=True)
    sender.start()
    uvicorn.run(app, host=environment.get("HOST", "127.0.0.1"), port=8000, log_config=None)
    stopping.set()
    sender.join(15)


if __name__ == "__main__":
    set_up()
    send_traces(f"{os.environ['AGENT']}-router", "")
    _start(dict(os.environ))
