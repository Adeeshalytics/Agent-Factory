"""Talks to a running agent through the admin endpoints, so forge needs no database access."""

import json
import re
from collections import Counter
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import httpx

from forge.lock.release import Release, parse_lock
from runtime.signin import ClientSignIn, SignInError


class AgentError(Exception):
    """No answer, so nobody knows whether anything has happened."""


class AgentRefused(AgentError):
    """The agent said no, and nothing has changed."""


class RunningAgent:
    """An agent behind its router."""

    def __init__(self, url: str, sign_in: ClientSignIn) -> None:
        # Closing waits up to a minute for the work under way.
        self._http = httpx.Client(base_url=url, timeout=90)
        self._sign_in = sign_in
        self.url = url

    def states(self) -> dict[str, str]:
        """Every release that was ever started, and what it does now."""
        found = self._send("GET", "/admin/releases").json()["releases"]
        return {each["release"]: each["state"] for each in found}

    def current(self) -> Release | None:
        """The release that takes new cases, in its own words. No file here could prove that."""
        for version, state in self.states().items():
            if state in ("open", "closed"):
                return self.lock(version)
        return None

    def lock(self, version: str) -> Release:
        text = self._manage("GET", version, "lock").text
        return parse_lock(text, f"the lock of release {version} at {self.url}")

    def waiting(self) -> dict[str, dict[str, int]]:
        """How many cases of each release have stopped at each step, whether paused or failed."""
        found: dict[str, Counter[str]] = {}
        for case in self._send("GET", "/admin/cases").json()["cases"]:
            found.setdefault(case["release"], Counter())[case["step"]] += 1
        return {version: dict(sorted(steps.items())) for version, steps in found.items()}

    def check(self, version: str, cases_of: str | None = None) -> tuple[list[str], list[str]]:
        """What keeps a release from working, also with the waiting cases of another one.

        And what is only good to know.
        """
        query = f"?cases_of={cases_of}" if cases_of else ""
        found = self._manage("GET", version, f"check{query}").json()
        return found["problems"], found.get("notes", [])

    def record(self, case: str) -> tuple[Release, list[dict[str, Any]]]:
        """What each step of a case wrote, without the redacted fields, and the release it is in."""
        if not re.fullmatch(r"\w+", case):
            raise AgentRefused(f'"{case}" is not the id of a case')
        found = self._send("GET", f"/admin/cases/{case}/record").json()
        lock = parse_lock(json.dumps(found["lock"]), f"the lock at {self.url}")
        return lock, found["steps"]

    def audit(self, case: str | None = None) -> Iterator[list[dict[str, Any]]]:
        """The audit log in pages, oldest first. Of one case, or all of it."""
        after = 0
        only = f"&case={quote(case)}" if case else ""
        while found := self._send("GET", f"/admin/audit?after={after}{only}").json()["events"]:
            yield found
            after = found[-1]["number"]

    def close(self, version: str) -> None:
        self._manage("POST", version, "close")

    def open(self, version: str, after: str | None = None, take_cases: bool = False) -> None:
        self._manage("POST", version, "open", {"after": after, "take_cases": take_cases})

    def _manage(self, method: str, version: str, action: str, body: Any = None) -> httpx.Response:
        return self._send(method, f"/admin/releases/{version}/{action}", body)

    def _send(self, method: str, path: str, body: Any = None) -> httpx.Response:
        try:
            headers = {"Authorization": f"Bearer {self._sign_in.token()}"}
            response = self._http.request(method, path, json=body, headers=headers)
        except SignInError as error:
            raise AgentRefused(str(error)) from error
        except httpx.HTTPError as error:
            raise AgentError(f"no answer from the agent at {self.url}: {error}") from error
        if response.is_error:
            try:
                reason = response.json()["detail"]
            except (ValueError, KeyError, TypeError):
                reason = f"HTTP {response.status_code}"
            # A server error may come from halfway through.
            kind = AgentRefused if response.is_client_error else AgentError
            raise kind(f"the agent at {self.url} refused {method} {path}: {reason}")
        return response
