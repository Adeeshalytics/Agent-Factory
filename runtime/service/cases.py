"""The cases of an agent, and the only way to move one forward.

The release that runs a case writes down where it stopped. A later release may not know that step,
and LangGraph would then call the case finished.
"""

import logging
import time
from collections.abc import Callable
from typing import Any, LiteralString
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg_pool import ConnectionPool

Graph = CompiledStateGraph[Any, Any, Any, Any]
Pool = ConnectionPool[Connection[DictRow]]

TABLES = """
CREATE TABLE IF NOT EXISTS cases (
    agent text NOT NULL,
    id text NOT NULL,
    status text NOT NULL CHECK (status IN ('running', 'paused', 'failed', 'finished')),
    -- Where the case goes on. Empty if it never will.
    step text,
    release text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent, id)
);
CREATE INDEX IF NOT EXISTS unfinished_cases ON cases (agent) WHERE step IS NOT NULL;
CREATE TABLE IF NOT EXISTS intake (
    agent text PRIMARY KEY,
    open boolean NOT NULL
);
"""

log = logging.getLogger(__name__)


class Refused(Exception):
    """The request cannot be carried out, and nothing has changed."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status


class Cases:
    def __init__(self, pool: Pool, graph: Graph, agent: str, version: str) -> None:
        self._pool = pool
        self._graph = graph
        self._agent = agent
        self._release = version

    def prepare(self) -> None:
        """Create the tables, and settle cases that were running when the last process died.

        Only one process serves an agent, so nobody else can be running them.
        """
        with self._pool.connection() as db, db.transaction():
            # Two processes that start together must not create the tables at the same time.
            db.execute("SELECT pg_advisory_xact_lock(hashtext('agent-tables'))")
            db.execute(TABLES, prepare=False)
            # A new agent stays closed until somebody has checked it.
            db.execute(
                "INSERT INTO intake (agent, open) VALUES (%s, false) ON CONFLICT DO NOTHING",
                [self._agent],
            )
        for case in self.unfinished():
            if case["status"] == "running":
                self._settle(case["id"])

    # What callers do

    def start(self, given: dict[str, Any], first_step: str) -> dict[str, Any]:
        case = uuid4().hex
        with self._pool.connection() as db, db.transaction():
            self._stop_if_closed(db)
            db.execute(
                "INSERT INTO cases (agent, id, status, step, release)"
                " VALUES (%s, %s, 'running', %s, %s)",
                [self._agent, case, first_step, self._release],
            )
        return self._run(case, given)

    def answer(self, case: str, answer: str) -> dict[str, Any]:
        def check(state: Any) -> None:
            allowed = _answers(state.interrupts[0].response_schema)
            if answer not in allowed:
                raise Refused(422, f"the answer must be one of: {', '.join(sorted(allowed))}")

        self._take(case, "paused", check)
        return self._run(case, Command(resume=answer))

    def retry(self, case: str) -> dict[str, Any]:
        """Run the step a case failed in once more."""
        self._take(case, "failed", lambda state: None)
        return self._run(case, None)

    def get(self, case: str) -> dict[str, Any]:
        with self._pool.connection() as db:
            found = db.execute(
                "SELECT id, status, step, release FROM cases WHERE agent = %s AND id = %s",
                [self._agent, case],
            ).fetchone()
        if found is None:
            raise Refused(404, "there is no such case")
        if found["status"] == "paused":
            interrupts = self._graph.get_state(_config(case)).interrupts
            found["question"] = interrupts[0].value if interrupts else None
        return found

    # What an upgrade needs

    def unfinished(self) -> list[dict[str, Any]]:
        with self._pool.connection() as db:
            return db.execute(
                "SELECT id, status, step FROM cases WHERE agent = %s AND step IS NOT NULL"
                " ORDER BY updated_at, id",
                [self._agent],
            ).fetchall()

    def is_open(self) -> bool:
        with self._pool.connection() as db:
            row = db.execute("SELECT open FROM intake WHERE agent = %s", [self._agent]).fetchone()
        return row is not None and bool(row["open"])

    def set_open(self, is_open: bool, wait: float = 60) -> None:
        """Closing holds back new cases and answers, and waits for the work already under way."""
        with self._pool.connection() as db:
            # Waits for every request that has just seen the agent open.
            db.execute("UPDATE intake SET open = %s WHERE agent = %s", [is_open, self._agent])
        if is_open:
            return
        end = time.monotonic() + wait
        while busy := [case["id"] for case in self.unfinished() if case["status"] == "running"]:
            if time.monotonic() > end:
                raise Refused(503, f"{len(busy)} cases are still running after {wait:g} seconds")
            time.sleep(0.1)

    def lost(self) -> list[str]:
        """Waiting cases that this release does not see at the step where they stopped."""
        return [
            f'case {case["id"]} waits at "{case["step"]}", which this release does not know'
            for case in self.unfinished()
            if not self._sees(self._graph.get_state(_config(case["id"])), case["step"])
        ]

    # Inside

    def _take(self, case: str, status: LiteralString, check: Callable[[Any], None]) -> None:
        """Mark a waiting case as running, so that nobody else can move it."""
        # Before the transaction, which would otherwise hold one connection and wait for another.
        state = self._graph.get_state(_config(case))
        with self._pool.connection() as db, db.transaction():
            self._stop_if_closed(db)
            row = db.execute(
                "SELECT status, step FROM cases WHERE agent = %s AND id = %s FOR UPDATE",
                [self._agent, case],
            ).fetchone()
            if row is None:
                raise Refused(404, "there is no such case")
            if row["status"] != status:
                raise Refused(409, f"the case is {row['status']}, not {status}")
            step = row["step"]
            if step is None:
                raise Refused(409, "the case stopped before anything was saved: start a new one")
            if not self._sees(state, step):
                # Resuming anyway would change nothing and report the case as finished.
                raise Refused(409, f'release {self._release} does not know the step "{step}"')
            check(state)
            db.execute(
                "UPDATE cases SET status = 'running', updated_at = now()"
                " WHERE agent = %s AND id = %s",
                [self._agent, case],
            )

    def _stop_if_closed(self, db: Connection[DictRow]) -> None:
        # The lock on the row makes closing wait until this case counts as running.
        row = db.execute(
            "SELECT open FROM intake WHERE agent = %s FOR SHARE", [self._agent]
        ).fetchone()
        if row is None or not row["open"]:
            raise Refused(503, "the agent is closed for an upgrade: try again shortly")

    def _run(self, case: str, given: Any) -> dict[str, Any]:
        try:
            self._graph.invoke(given, _config(case))
        except Exception:
            # The error may quote personal data, so callers only learn where the case stopped.
            log.exception("case %s failed", case)
        self._settle(case)
        return self.get(case)

    def _settle(self, case: str) -> None:
        """Write down where a case has stopped."""
        state = self._graph.get_state(_config(case))
        step: str | None
        if state.interrupts:
            status, step = "paused", state.next[0]
        elif state.next:
            status, step = "failed", state.next[0]
        elif state.values:
            status, step = "finished", None
        else:
            status, step = "failed", None
        with self._pool.connection() as db:
            db.execute(
                "UPDATE cases SET status = %s, step = %s, release = %s, updated_at = now()"
                " WHERE agent = %s AND id = %s",
                [status, step, self._release, self._agent, case],
            )

    @staticmethod
    def _sees(state: Any, step: str | None) -> bool:
        return step in state.next


def _answers(schema: dict[str, Any]) -> list[str]:
    """An approval with a single answer has a "const" instead of a list."""
    return list(schema.get("enum") or [schema["const"]])


def _config(case: str) -> RunnableConfig:
    return {"configurable": {"thread_id": case}}
