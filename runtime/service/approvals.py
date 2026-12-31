"""No write without a person who agreed to exactly this write.

The graph of an agent already asks before it writes. This check does not trust it: it stands between
the agent and its tool servers, knows only the spec and what the API has recorded, and holds even if
the graph is wrong or the model does whatever an attacker tells it.
"""

import json
from collections.abc import Mapping
from typing import Any

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from runtime.service import audit
from runtime.service.leases import LeaseLost, held
from runtime.service.store import Pool
from runtime.tools import KEY, Server

END = "end"


class NotApproved(Exception):
    """Nobody has agreed to this write, so it did not happen."""


def record(
    db: Connection[DictRow],
    agent: str,
    release: str,
    case: str,
    step: str,
    answer: str,
    shown: Any,
    client: str,
) -> None:
    """Keep who answered a question, and what they were shown."""
    db.execute(
        "INSERT INTO approvals (agent, case_id, step, answer, client, release, shown)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)",
        [agent, case, step, answer, client, release, Jsonb(shown)],
    )


class Approvals:
    """What the spec of a release says about its writes."""

    def __init__(self, pool: Pool, agent: str, release: str, spec: dict[str, Any]) -> None:
        self._pool = pool
        self._agent = agent
        self._release = release
        self._spec = spec

    def guard(self, servers: Mapping[str, Server]) -> dict[str, Server]:
        """Other agents and the context store have no write tools and stay as they are."""
        with_tools = {tool["server"] for tool in self._spec["tools"].values()}
        return {
            name: _Guarded(name, server, self) if name in with_tools else server
            for name, server in servers.items()
        }

    def is_read(self, server: str, tool: str) -> bool:
        found = self._spec["tools"].get(tool)
        if found is None or found["server"] != server:
            raise NotApproved(f'this agent has no tool "{tool}" at "{server}"')
        return bool(found["access"] == "read")

    def check(self, tool: str, arguments: dict[str, Any]) -> None:
        """Note the write in the audit log if it was approved, and stop it if not."""
        lease = held()
        if lease is None:
            raise NotApproved(f"{tool} was called outside of a case")
        with self._pool.connection() as db, db.transaction():
            # Until this transaction ends, nobody else can take the case over.
            job = db.execute(
                "SELECT case_id FROM jobs WHERE id = %s AND attempts = %s FOR SHARE",
                [lease.job, lease.attempt],
            ).fetchone()
            if job is None:
                raise LeaseLost(f"job {lease.job} was taken over after attempt {lease.attempt}")
            case = job["case_id"]
            problem, approval = self._problem(db, case, tool, arguments)
            kind = "write.refused" if problem else "write.approved"
            audit.write(
                db, self._agent, kind, self._release, case=case, tool=tool,
                approval=approval, key=str(arguments.get(KEY)), reason=problem,
            )  # fmt: skip
        if problem:
            raise NotApproved(f"{tool}: {problem}")

    def _problem(
        self, db: Connection[DictRow], case: str, tool: str, arguments: dict[str, Any]
    ) -> tuple[str | None, int | None]:
        """What is wrong with a write, and the approval it relies on."""
        gate = self._spec["tools"][tool]["approval"]
        found = db.execute(
            "SELECT id, answer, shown FROM approvals"
            " WHERE agent = %s AND case_id = %s AND step = ANY(%s) ORDER BY id DESC LIMIT 1",
            [self._agent, case, self._names(gate)],
        ).fetchone()
        if found is None:
            return "nobody was asked", None
        approval = found["id"]
        if found["answer"] not in self._answers(gate, tool):
            return "the answer was another one", approval
        shown = {**found["shown"], self._spec["steps"][gate]["output"][0]: found["answer"]}
        given = {name: value for name, value in arguments.items() if name != KEY}
        # As it looks after being saved, like the question.
        for name, value in json.loads(json.dumps(given)).items():
            if value != shown.get(name):
                return f'"{name}" is not what the person was shown', approval
        # The key names the case, the step, its number in the case and the call in it.
        key = str(arguments.get(KEY))
        parts = key.split(":")
        if len(parts) != 4 or parts[0] != case:
            return "the key belongs to another case", approval
        if parts[1] not in {n for step in self._writers(tool) for n in self._names(step)}:
            return "the step may not call it", approval
        # A second write in the same place needs another approval. The same one again does not.
        place = f"{parts[1]}:{parts[3]}"
        first = db.execute(
            "INSERT INTO approved_writes (approval, tool, place, key) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (approval, tool, place) DO UPDATE SET key = approved_writes.key"
            " RETURNING key",
            [approval, tool, place, key],
        ).fetchone()
        assert first is not None
        return ("the approval was used already" if first["key"] != key else None), approval

    def _names(self, step: str) -> list[str]:
        """A step, and what it was called in earlier releases."""
        return [step, *(old for old, new in self._spec["moves"].items() if new == step)]

    def _writers(self, tool: str) -> list[str]:
        return [name for name, s in self._spec["steps"].items() if tool in s.get("use", [])]

    def _answers(self, gate: str, tool: str) -> list[str]:
        """The answers after which the tool can be called without passing the question again."""
        writers = set(self._writers(tool))
        return [
            answer
            for answer, first in self._spec["steps"][gate]["routes"].items()
            if writers & self._reached(first, gate)
        ]

    def _reached(self, first: str, gate: str) -> set[str]:
        found, queue = set[str](), [first]
        while queue:
            name = queue.pop()
            if name in found or name in (END, gate):
                continue
            found.add(name)
            step = self._spec["steps"][name]
            queue += step["routes"].values() if "routes" in step else [step["next"]]
        return found


class _Guarded:
    def __init__(self, name: str, server: Server, approvals: Approvals) -> None:
        self._name = name
        self._server = server
        self._approvals = approvals

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        if not self._approvals.is_read(self._name, tool):
            self._approvals.check(tool, arguments)
        return self._server.call(tool, arguments)
