"""Which release a request belongs to, and how to reach it."""

import logging
from collections.abc import Callable
from typing import Any

import httpx
from fastapi import Response

from runtime.service import audit
from runtime.service.cases import ELSEWHERE
from runtime.service.problems import Refused
from runtime.service.signin import Caller
from runtime.service.store import Pool
from runtime.tracing import traceparent

log = logging.getLogger(__name__)

# The headers of an answer that a caller gets. The rest is about the connection to the release.
KEPT = {"content-type", "retry-after", "www-authenticate"}

# Upgrades, callback addresses and dead letters. The other two scopes are set in agent.yaml.
ADMIN_SCOPE = "agents.admin"

DEFAULT_API = {
    "scopes": {"start": "cases.write", "approve": "cases.approve"},
    "rate_limit": "60/minute",
}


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

    def audit(self, after: int, case: str | None) -> list[dict[str, Any]]:
        with self._pool.connection() as db:
            return audit.read(db, self._agent, after, case)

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
        method: str,
        path: str,
        body: bytes = b"",
        client: str = "",
        key: str | None = None,
    ) -> Response:
        """Ask the release that find names, and look once more if it says it is not the one."""
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Agent-Client": client,
            "Content-Type": "application/json",
            "traceparent": traceparent() or "",
        }
        if key is not None:
            headers["Idempotency-Key"] = key
        for _ in range(3):
            release = find()
            url = self._address.format(release=release.replace(".", "-")) + path
            try:
                answer = self._http.request(method, url, headers=headers, content=body)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # It may have shut down since, after its last case.
                log.warning("release %s cannot be reached", release)
                continue
            except httpx.HTTPError:
                log.exception("release %s did not answer", release)
                raise Refused(502, "no answer: look at the case before trying again") from None
            if answer.status_code != ELSEWHERE:
                kept = {n: v for n, v in answer.headers.items() if n in KEPT}
                return Response(answer.content, answer.status_code, kept)
        raise Refused(503, "the agent cannot be reached: try again shortly")
