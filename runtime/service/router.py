"""The fixed address of an agent. Sends each request to the release it belongs to.

New cases go to the current release. A case stays with the release recorded on it, because another
one may not know the step where it waits. Starts with: python -m runtime.service.router
"""

import logging
import os
from collections.abc import Callable
from typing import Annotated, Any

import httpx
import uvicorn
from fastapi import APIRouter, Depends, FastAPI, Request, Response

from runtime.service.app import admin_only, refused
from runtime.service.cases import ELSEWHERE, Refused
from runtime.service.store import Pool, create_tables, open_pool

log = logging.getLogger(__name__)

# About one connection, not about the request.
HOP = {
    "connection", "content-length", "host", "keep-alive", "te", "trailer", "transfer-encoding",
    "upgrade",
}  # fmt: skip


async def _body(request: Request) -> bytes:
    return await request.body()


Body = Annotated[bytes, Depends(_body)]


class Releases:
    """Which release a request belongs to, and how to reach it."""

    def __init__(self, pool: Pool, agent: str, address: str, http: httpx.Client) -> None:
        self._pool = pool
        self._agent = agent
        self._address = address
        self._http = http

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

    def of_case(self, case: str) -> str:
        with self._pool.connection() as db:
            row = db.execute(
                "SELECT step, release FROM cases WHERE agent = %s AND id = %s",
                [self._agent, case],
            ).fetchone()
        if row is None:
            raise Refused(404, "there is no such case")
        # The release of a finished case may be gone, and any other can say how it ended.
        return self.current() if row["step"] is None else str(row["release"])

    def known(self, release: str) -> str:
        """The name becomes part of an address, so only one from the table will do."""
        if release not in {each["release"] for each in self.all()}:
            raise Refused(404, f"there is no release {release}")
        return release

    def send(self, find: Callable[[], str], path: str, request: Request, body: bytes) -> Response:
        """Ask the release that find names, and look once more if it says it is not the one."""
        headers = [(name, value) for name, value in request.headers.items() if name not in HOP]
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


def create_router(releases: Releases, admin_token: str) -> FastAPI:
    app = FastAPI(title="router")
    app.add_exception_handler(Refused, refused)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/cases")
    def start(request: Request, body: Body) -> Response:
        return releases.send(releases.current, "/v1/cases", request, body)

    @app.get("/v1/cases/{case}")
    def get(case: str, request: Request, body: Body) -> Response:
        return releases.send(lambda: releases.of_case(case), f"/v1/cases/{case}", request, body)

    @app.post("/v1/cases/{case}/{action}")
    def act(case: str, action: str, request: Request, body: Body) -> Response:
        if action not in ("decision", "retry"):
            raise Refused(404, "there is no such action")
        path = f"/v1/cases/{case}/{action}"
        return releases.send(lambda: releases.of_case(case), path, request, body)

    admin = APIRouter(prefix="/admin", dependencies=[admin_only(admin_token)])

    @admin.get("/cases")
    def unfinished(status: str | None = None) -> dict[str, Any]:
        found = [case for case in releases.cases() if status in (None, case["status"])]
        return {"cases": found}

    @admin.get("/cases/{case}/record")
    def record(case: str, request: Request, body: Body) -> Response:
        path = f"/admin/cases/{case}/record"
        return releases.send(lambda: releases.of_case(case), path, request, body)

    @admin.get("/releases")
    def list_releases() -> dict[str, Any]:
        return {"releases": releases.all()}

    @admin.api_route("/releases/{release}/{action}", methods=["GET", "POST"])
    def manage(release: str, action: str, request: Request, body: Body) -> Response:
        if action not in ("lock", "check", "close", "open"):
            raise Refused(404, "there is no such action")
        return releases.send(lambda: releases.known(release), f"/admin/{action}", request, body)

    app.include_router(admin)
    return app


def _start(environment: dict[str, str]) -> None:
    pool = open_pool(environment["DATABASE_URL"])
    create_tables(pool)
    # A release may close an idle connection just as the next request is sent on it.
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=0)
    # A case runs inside the request.
    http = httpx.Client(timeout=httpx.Timeout(300, connect=5), limits=limits, trust_env=False)
    releases = Releases(pool, environment["AGENT"], environment["RELEASE_URL"], http)
    app = create_router(releases, environment["ADMIN_TOKEN"])
    uvicorn.run(app, host=environment.get("HOST", "127.0.0.1"), port=8000)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    _start(dict(os.environ))
