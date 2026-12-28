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

from runtime.service.store import Pool, create_tables
from runtime.tracing import span

Graph = CompiledStateGraph[Any, Any, Any, Any]

log = logging.getLogger(__name__)

# HTTP 421: nothing has happened here, and the router should look again for the right release.
ELSEWHERE = 421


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
        """Register the release, and settle cases it was running when its last process died.

        Only one process serves a release, so nobody else can be running them.
        """
        create_tables(self._pool)
        with self._pool.connection() as db:
            db.execute(
                "INSERT INTO releases (agent, release, state) VALUES (%s, %s, 'new')"
                " ON CONFLICT DO NOTHING",
                [self._agent, self._release],
            )
        for case in self.unfinished():
            if case["status"] == "running":
                self._settle(case["id"])

    # What callers do

    def start(self, given: dict[str, Any], first_step: str) -> dict[str, Any]:
        case = uuid4().hex
        with self._pool.connection() as db, db.transaction():
            self._check_open(db, "open")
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

    def get(self, case: str, check_mine: bool = True) -> dict[str, Any]:
        with self._pool.connection() as db:
            found = db.execute(
                "SELECT id, status, step, release FROM cases WHERE agent = %s AND id = %s",
                [self._agent, case],
            ).fetchone()
        if found is None:
            raise Refused(404, "there is no such case")
        if found["status"] == "paused":
            if check_mine:
                self._check_mine(found)
            interrupts = self._graph.get_state(_config(case)).interrupts
            found["question"] = interrupts[0].value if interrupts else None
        return found

    def record(self, case: str) -> list[dict[str, Any]]:
        """What every step of a case left behind, oldest first, beginning with what it was given."""
        self.get(case, check_mine=False)
        past = reversed(list(self._graph.get_state_history(_config(case))))
        return [
            {"step": task.name, "wrote": task.result or {}}
            for state in past
            for task in state.tasks
        ]

    # What an upgrade needs

    def unfinished(self, release: str | None = None) -> list[dict[str, Any]]:
        """The cases that belong to this release, or to another one."""
        with self._pool.connection() as db:
            return self._unfinished(db, release or self._release)

    def lost(self, release: str) -> list[str]:
        """Cases of another release that this one would not see at the step where they stopped."""
        return [
            f'case {case["id"]} waits at "{case["step"]}", which this release does not know'
            for case in self.unfinished(release)
            if not self._sees(self._graph.get_state(_config(case["id"])), case["step"])
        ]

    def close(self, wait: float = 60) -> None:
        """Hold back new cases and answers, and wait for the work already under way."""
        with self._pool.connection() as db, db.transaction():
            # Waits for every request that has just seen the release open.
            state = self._states(db).get(self._release)
            if state not in ("open", "closed"):
                raise Refused(409, f"release {self._release} is {state}, not the current one")
            self._set_state(db, self._release, "closed")
        end = time.monotonic() + wait
        while busy := [case["id"] for case in self.unfinished() if case["status"] == "running"]:
            if time.monotonic() > end:
                raise Refused(503, f"{len(busy)} cases are still running after {wait:g} seconds")
            time.sleep(0.1)

    def open(self, after: str | None = None, take_cases: bool = False) -> None:
        """Become the current release, all at once or not at all.

        The release before either hands over its waiting cases or stays to finish them.
        """
        with self._pool.connection() as db, db.transaction():
            states = self._states(db)
            current = next((r for r, state in states.items() if state in ("open", "closed")), None)
            if current != self._release:
                if current != after:
                    raise Refused(409, f"the current release is {current}, not {after}")
                if states[self._release] != "new":
                    raise Refused(409, f"release {self._release} has been replaced already")
                if after is not None:
                    self._replace(db, after, states[after], take_cases)
            self._set_state(db, self._release, "open")

    def is_over(self) -> bool:
        """Whether this release has been replaced and has no case left to finish."""
        with self._pool.connection() as db, db.transaction():
            state = self._states(db)[self._release]
            if state == "draining" and not self._unfinished(db, self._release):
                self._set_state(db, self._release, "retired")
                return True
            return state == "retired"

    # Inside

    def _take(self, case: str, status: LiteralString, check: Callable[[Any], None]) -> None:
        """Mark a waiting case as running, so that nobody else can move it."""
        # Before the transaction, which would otherwise hold one connection and wait for another.
        state = self._graph.get_state(_config(case))
        with self._pool.connection() as db, db.transaction():
            self._check_open(db, "open", "draining")
            row = db.execute(
                "SELECT status, step, release FROM cases WHERE agent = %s AND id = %s FOR UPDATE",
                [self._agent, case],
            ).fetchone()
            if row is None:
                raise Refused(404, "there is no such case")
            if row["step"] is not None:  # Any release can say that a case is over.
                self._check_mine(row)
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

    def _check_open(self, db: Connection[DictRow], *states: str) -> None:
        # The lock on the row makes closing wait until this case counts as running.
        row = db.execute(
            "SELECT state FROM releases WHERE agent = %s AND release = %s FOR SHARE",
            [self._agent, self._release],
        ).fetchone()
        state = row["state"] if row else "new"
        if state == "closed":
            raise Refused(503, "the agent is closed for an upgrade: try again shortly")
        if state not in states:
            raise Refused(ELSEWHERE, f"release {self._release} does not take this: it is {state}")

    def _check_mine(self, case: DictRow) -> None:
        if case["release"] != self._release:
            raise Refused(ELSEWHERE, f"the case belongs to release {case['release']}")

    def _states(self, db: Connection[DictRow]) -> dict[str, str]:
        """The state of every release, locked in the same order by everybody."""
        rows = db.execute(
            "SELECT release, state FROM releases WHERE agent = %s ORDER BY release FOR UPDATE",
            [self._agent],
        ).fetchall()
        return {row["release"]: row["state"] for row in rows}

    def _set_state(self, db: Connection[DictRow], release: str, state: str) -> None:
        db.execute(
            "UPDATE releases SET state = %s WHERE agent = %s AND release = %s",
            [state, self._agent, release],
        )

    def _replace(self, db: Connection[DictRow], old: str, state: str, take_cases: bool) -> None:
        if not take_cases:
            self._set_state(db, old, "draining")
            return
        busy = any(case["status"] == "running" for case in self._unfinished(db, old))
        if state != "closed" or busy:
            raise Refused(409, f"release {old} has to be closed before it hands over its cases")
        db.execute(
            "UPDATE cases SET release = %s WHERE agent = %s AND release = %s AND step IS NOT NULL",
            [self._release, self._agent, old],
        )
        self._set_state(db, old, "retired")

    def _unfinished(self, db: Connection[DictRow], release: str) -> list[dict[str, Any]]:
        return db.execute(
            "SELECT id, status, step FROM cases"
            " WHERE agent = %s AND release = %s AND step IS NOT NULL ORDER BY updated_at, id",
            [self._agent, release],
        ).fetchall()

    def _run(self, case: str, given: Any) -> dict[str, Any]:
        try:
            with span("case", {"agent.case": case, "agent.release": self._release}):
                self._graph.invoke(given, _config(case))
        except Exception:
            # The error may quote personal data, so callers only learn where the case stopped.
            log.exception("case %s failed", case)
        self._settle(case)
        # The case may have been handed over by now. Saying so would make the router repeat a
        # request that has been carried out.
        return self.get(case, check_mine=False)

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
                "UPDATE cases SET status = %s, step = %s, updated_at = now()"
                " WHERE agent = %s AND id = %s",
                [status, step, self._agent, case],
            )

    @staticmethod
    def _sees(state: Any, step: str | None) -> bool:
        return step in state.next


def _answers(schema: dict[str, Any]) -> list[str]:
    """An approval with a single answer has a "const" instead of a list."""
    return list(schema.get("enum") or [schema["const"]])


def _config(case: str) -> RunnableConfig:
    return {"configurable": {"thread_id": case}}
