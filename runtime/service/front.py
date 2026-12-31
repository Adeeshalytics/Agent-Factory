"""What callers can do with an agent, whichever protocol they speak: HTTP, A2A or MCP."""

import json
from typing import Any
from urllib.parse import quote

from fastapi import Response

from runtime.cards import contract_in
from runtime.service.problems import CODES, Refused
from runtime.service.releases import Releases
from runtime.service.signin import Caller

# What a caller needs for each action on a case.
ACTIONS = {"decision": "approve", "retry": "start", "cancel": "start"}


class Front:
    def __init__(self, releases: Releases) -> None:
        self._releases = releases
        self._about: dict[tuple[str, str], dict[str, Any]] = {}

    # Passed on as they are

    def send_start(self, by: Caller, body: bytes, key: str) -> Response:
        return self._releases.send(
            lambda: self._releases.for_new(by), "POST", "/v1/cases", body, by.client, key
        )

    def send_get(self, by: Caller, case: str, part: str = "") -> Response:
        path = f"/v1/cases/{quote(case)}{part}"
        return self._releases.send(lambda: self._releases.of_case(case, by, "read"), "GET", path)

    def send_action(self, by: Caller, case: str, action: str, body: bytes, key: str) -> Response:
        if action not in ACTIONS:
            raise Refused(404, "there is no such action")
        return self._releases.send(
            lambda: self._releases.of_case(case, by, ACTIONS[action]),
            "POST",
            f"/v1/cases/{quote(case)}/{action}",
            body,
            by.client,
            key,
        )

    # For protocols that have answers and errors of their own

    def start(self, by: Caller, given: dict[str, Any], key: str) -> dict[str, Any]:
        return _read(self.send_start(by, json.dumps(given).encode(), key))

    def get(self, by: Caller, case: str) -> dict[str, Any]:
        return _read(self.send_get(by, case))

    def act(self, by: Caller, case: str, action: str, key: str) -> dict[str, Any]:
        return _read(self.send_action(by, case, action, b"", key))

    # What the agent says about itself

    def about(self, what: str) -> dict[str, Any]:
        """A file that was generated for the current release. It never changes for that release."""
        release = self._releases.current()
        if (release, what) not in self._about:
            answer = self._releases.send(lambda: release, "GET", f"/about/{what}")
            self._about[release, what] = _read(answer)
        return self._about[release, what]

    def contract(self) -> dict[str, Any]:
        found = contract_in(self.about("agent_card"))
        if found is None:
            raise Refused(404, "this release has no contract")
        return found


def _read(answer: Response) -> dict[str, Any]:
    """The content of an answer, or the refusal it holds."""
    try:
        found: dict[str, Any] = json.loads(bytes(answer.body))
    except ValueError:
        found = {}
    if answer.status_code < 400:
        return found
    code = found.get("code") or CODES.get(answer.status_code, "error")
    raise Refused(answer.status_code, found.get("detail", "no reason was given"), code)
