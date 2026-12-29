"""The fixed address of an agent. Sends each request to the release it belongs to.

New cases go to the current release. A case stays with the release recorded on it, because another
one may not know the step where it waits. Starts with: python -m runtime.service.router

Sign-in, scopes, rate limits and callbacks are here, so they also cover releases from before them.
"""

import logging
import os
import threading
from collections.abc import Callable
from typing import Annotated, Any

import httpx
import uvicorn
from fastapi import APIRouter, Depends, FastAPI, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from runtime.service.callbacks import Callbacks
from runtime.service.cases import ELSEWHERE
from runtime.service.limits import Limiter, RedisLimiter
from runtime.service.problems import Refused, add_problems
from runtime.service.signin import Caller, SignIn
from runtime.service.store import Pool, create_tables, open_pool
from runtime.tracing import send_traces, traceparent

log = logging.getLogger(__name__)

# About one connection, or for the router alone.
HOP = {
    "agent-client", "authorization", "connection", "content-length", "host", "keep-alive", "te",
    "traceparent", "trailer", "transfer-encoding", "upgrade",
}  # fmt: skip


# Upgrades, callback addresses and dead letters. The other two scopes are set in agent.yaml.
ADMIN_SCOPE = "agents.admin"

MAX_BODY = 1_000_000

DEFAULT_API = {
    "scopes": {"start": "cases.write", "approve": "cases.approve"},
    "rate_limit": "60/minute",
}

# What a caller needs for each action on a case.
ACTIONS = {"decision": "approve", "retry": "start", "cancel": "start"}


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


class Releases:
    """Which release a request belongs to, and how to reach it."""

    def __init__(
        self, pool: Pool, agent: str, address: str, http: httpx.Client, token: str
    ) -> None:
        self._pool = pool
        self._agent = agent
        self._address = address
        self._http = http
        # Shows a release that a request comes from here.
        self._token = token

    def all(self) -> list[dict[str, Any]]:
        with self._pool.connection() as db:
            return db.execute(
                "SELECT release, state FROM releases WHERE agent = %s ORDER BY release",
                [self._agent],
            ).fetchall()

    def cases(self) -> list[dict[str, Any]]:
        with self._pool.connection() as db:
            return db.execute(
                "SELECT id, status, step, release FROM cases"
                " WHERE agent = %s AND step IS NOT NULL ORDER BY updated_at, id",
                [self._agent],
            ).fetchall()

    def current(self) -> str:
        for release in self.all():
            if release["state"] in ("open", "closed"):
                return str(release["release"])
        raise Refused(503, "no release has been opened yet")

    def api(self, release: str) -> dict[str, Any]:
        """The scopes and the rate limit of a release."""
        with self._pool.connection() as db:
            row = db.execute(
                "SELECT api FROM releases WHERE agent = %s AND release = %s",
                [self._agent, release],
            ).fetchone()
        return (row and row["api"]) or DEFAULT_API

    def for_new(self, caller: Caller) -> str:
        release = self.current()
        caller.need(self.api(release)["scopes"]["start"])
        return release

    def of_case(self, case: str, caller: Caller, wanted: str) -> str:
        """The release of a case, if the caller may do this with it.

        Whoever only starts cases sees no others, and does not learn that there are any.
        """
        with self._pool.connection() as db:
            row = db.execute(
                "SELECT step, release, client FROM cases WHERE agent = %s AND id = %s",
                [self._agent, case],
            ).fetchone()
        current = self.current() if row is None or row["step"] is None else str(row["release"])
        scopes = self.api(current)["scopes"]
        sees_all = scopes["approve"] in caller.scopes or ADMIN_SCOPE in caller.scopes
        if wanted == "approve":
            caller.need(scopes["approve"])
        elif wanted == "start" or not sees_all:
            caller.need(scopes["start"])
            sees_all = False
        # A case from before sign-in belongs to nobody.
        if row is None or not (sees_all or row["client"] in (None, caller.client)):
            raise Refused(404, "there is no such case")
        # The release of a finished case may be gone, and any other can say how it ended.
        return current

    def of_any_case(self, case: str) -> str:
        return self.of_case(case, Caller("", frozenset({ADMIN_SCOPE})), "read")

    def dead(self) -> list[dict[str, Any]]:
        """Failed cases that can go on from where they stopped."""
        with self._pool.connection() as db:
            return db.execute(
                "SELECT 'case-' || id AS id, 'case' AS kind, client, id AS \"case\", reason"
                " FROM cases WHERE agent = %s AND status = 'failed' AND step IS NOT NULL"
                " ORDER BY updated_at",
                [self._agent],
            ).fetchall()

    def known(self, release: str) -> str:
        """The name becomes part of an address, so only one from the table will do."""
        if release not in {each["release"] for each in self.all()}:
            raise Refused(404, f"there is no release {release}")
        return release

    def send(
        self,
        find: Callable[[], str],
        path: str,
        request: Request,
        body: bytes,
        client: str = "",
    ) -> Response:
        """Ask the release that find names, and look once more if it says it is not the one."""
        headers = [(name, value) for name, value in request.headers.items() if name not in HOP]
        headers += [("authorization", f"Bearer {self._token}"), ("agent-client", client)]
        headers.append(("traceparent", traceparent() or ""))
        for _ in range(3):
            release = find()
            url = self._address.format(release=release.replace(".", "-")) + path
            try:
                answer = self._http.request(
                    request.method, url, params=request.query_params, headers=headers, content=body
                )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # It may have shut down since, after its last case.
                log.warning("release %s cannot be reached", release)
                continue
            except httpx.HTTPError:
                log.exception("release %s did not answer", release)
                raise Refused(502, "no answer: look at the case before trying again") from None
            if answer.status_code != ELSEWHERE:
                left_out = {*HOP, "content-encoding"}
                kept = {n: v for n, v in answer.headers.items() if n not in left_out}
                return Response(answer.content, answer.status_code, kept)
        raise Refused(503, "the agent cannot be reached: try again shortly")


def create_router(
    releases: Releases, callbacks: Callbacks, sign_in: SignIn, limiter: Limiter
) -> FastAPI:
    app = FastAPI(title="router")
    add_problems(app, "request", trust_traces=False)

    def signed_in(authorization: Annotated[str, Header()] = "") -> Caller:
        return sign_in.caller(authorization)

    def admitted(
        request: Request,
        caller: Annotated[Caller, Depends(signed_in)],
        idempotency_key: Annotated[str, Header()] = "",
    ) -> Caller:
        limiter.take(caller.client, releases.api(releases.current())["rate_limit"])
        if request.method == "POST" and not 0 < len(idempotency_key) <= 255:
            reason = "send an Idempotency-Key, and the same one again if you repeat this request"
            raise Refused(400, reason, "key_missing")
        return caller

    def admin_only(caller: Annotated[Caller, Depends(signed_in)]) -> None:
        caller.need(ADMIN_SCOPE)

    By = Annotated[Caller, Depends(admitted)]

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/cases")
    def start(request: Request, body: Body, by: By) -> Response:
        return releases.send(lambda: releases.for_new(by), "/v1/cases", request, body, by.client)

    @app.get("/v1/cases/{case}")
    def get(case: str, request: Request, body: Body, by: By) -> Response:
        path = f"/v1/cases/{case}"
        return releases.send(lambda: releases.of_case(case, by, "read"), path, request, body)

    @app.post("/v1/cases/{case}/{action}")
    def act(case: str, action: str, request: Request, body: Body, by: By) -> Response:
        if action not in ACTIONS:
            raise Refused(404, "there is no such action")
        path = f"/v1/cases/{case}/{action}"
        return releases.send(
            lambda: releases.of_case(case, by, ACTIONS[action]), path, request, body, by.client
        )

    admin = APIRouter(prefix="/admin", dependencies=[Depends(admin_only)])

    @admin.get("/cases")
    def unfinished(status: str | None = None) -> dict[str, Any]:
        found = [case for case in releases.cases() if status in (None, case["status"])]
        return {"cases": found}

    @admin.get("/cases/{case}/record")
    def record(case: str, request: Request, body: Body) -> Response:
        path = f"/admin/cases/{case}/record"
        return releases.send(lambda: releases.of_any_case(case), path, request, body)

    @admin.get("/releases")
    def list_releases() -> dict[str, Any]:
        return {"releases": releases.all()}

    @admin.api_route("/releases/{release}/{action}", methods=["GET", "POST"])
    def manage(release: str, action: str, request: Request, body: Body) -> Response:
        if action not in ("lock", "check", "close", "open"):
            raise Refused(404, "there is no such action")
        return releases.send(lambda: releases.known(release), f"/admin/{action}", request, body)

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
    def replay(letter: str, request: Request, body: Body) -> Response:
        kind, _, case = letter.partition("-")
        if kind == "case":
            path = f"/v1/cases/{case}/retry"
            return releases.send(lambda: releases.of_any_case(case), path, request, b"")
        callbacks.replay(letter)
        return Response(status_code=202)

    app.include_router(admin)
    return app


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
    app = create_router(releases, callbacks, sign_in, limiter)
    stopping = threading.Event()
    sender = threading.Thread(target=callbacks.deliver_until, args=[stopping], daemon=True)
    sender.start()
    uvicorn.run(app, host=environment.get("HOST", "127.0.0.1"), port=8000)
    stopping.set()
    sender.join(15)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    send_traces(f"{os.environ['AGENT']}-router", "")
    _start(dict(os.environ))
