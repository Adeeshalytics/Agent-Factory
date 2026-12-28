"""Talks to a running agent through its admin endpoints, so forge needs no database access."""

from collections import Counter
from typing import Any

import httpx

from forge.lock.release import Release, parse_lock


class AgentError(Exception):
    pass


class RunningAgent:
    def __init__(self, url: str, token: str) -> None:
        # Closing waits up to a minute for the work under way.
        self._http = httpx.Client(
            base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=90
        )
        self.url = url

    def release(self) -> Release:
        """What is running now, in its own words. No file here could prove that."""
        return parse_lock(self._send("GET", "/admin/release").text, f"the lock of {self.url}")

    def waiting(self) -> dict[str, int]:
        """How many cases have stopped at each step, whether paused or failed."""
        cases = self._send("GET", "/admin/cases").json()["cases"]
        return dict(sorted(Counter(case["step"] for case in cases).items()))

    def problems(self) -> list[str]:
        found: list[str] = self._send("GET", "/admin/check").json()["problems"]
        return found

    def set_open(self, release: Release, is_open: bool) -> None:
        self._send("PUT", "/admin/intake", {"open": is_open, "release": release.hash})

    def _send(self, method: str, path: str, body: Any = None) -> httpx.Response:
        try:
            response = self._http.request(method, path, json=body)
        except httpx.HTTPError as error:
            raise AgentError(f"no answer from the agent at {self.url}: {error}") from error
        if response.is_error:
            try:
                reason = response.json()["detail"]
            except (ValueError, KeyError, TypeError):
                reason = f"HTTP {response.status_code}"
            raise AgentError(f"the agent at {self.url} refused {method} {path}: {reason}")
        return response
