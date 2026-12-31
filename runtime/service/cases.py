"""The cases of an agent, and the only way to move one forward.

The release that runs a case writes down where it stopped. A later release may not know that step,
and LangGraph would then call the case finished.

A request only saves a job. Workers do the jobs, and a case counts as running until its job is done.
"""

import logging
import os
import socket
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, LiteralString
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from psycopg import Connection, sql
from psycopg.rows import DictRow
from psycopg.types.json import Json, Jsonb

from runtime.context import Snapshot, asking_for, keeping
from runtime.limits import Limits, StepLimit, TimeLimit, counting
from runtime.service import approvals, audit
from runtime.service.leases import Lease, LeaseLost, held, holding
from runtime.service.problems import Refused
from runtime.service.store import Pool, create_tables
from runtime.tracing import request_trace, traceparent

Graph = CompiledStateGraph[Any, Any, Any, Any]

log = logging.getLogger(__name__)

# HTTP 421: nothing has happened here, and the router should look again for the right release.
ELSEWHERE = 421

# How long a job of a dead worker waits for another one, in seconds.
LEASE = 30.0
# A job that brings down every worker must not go round for ever.
MAX_ATTEMPTS = 10


@dataclass(frozen=True)
class Asked:
    """Who asks for something, and how to recognise the same request when it comes again."""

    client: str = ""
    key: str | None = None
    content: str = ""


NOBODY = Asked()


class Cases:
    def __init__(
        self,
        pool: Pool,
        graph: Graph,
        agent: str,
        version: str,
        api: dict[str, Any] | None = None,
        results: Collection[str] = (),
        lease: float = LEASE,
        limits: Limits = Limits(),  # noqa: B008
    ) -> None:
        self._pool = pool
        self._graph = graph
        self._agent = agent
        self._release = version
        self._api = api
        # The fields a caller sees once a case is finished.
        self._results = results
        self._lease = lease
        self._owner = f"{socket.gethostname()}:{os.getpid()}"
        self._limits = limits
        # Jobs that a thread of this process is working on: the case, and since when.
        self._busy: dict[Lease, tuple[str, float]] = {}
        self._waiting = threading.Semaphore(0)

    def prepare(self) -> None:
        """Register the release, and settle cases that count as running but have no job."""
        create_tables(self._pool)
        with self._pool.connection() as db:
            db.execute(
                "INSERT INTO releases (agent, release, state, api) VALUES (%s, %s, 'new', %s)"
                " ON CONFLICT (agent, release) DO UPDATE SET api = excluded.api",
                [self._agent, self._release, Jsonb(self._api)],
            )
            lost = db.execute(
                "SELECT id FROM cases c WHERE agent = %s AND release = %s AND status = 'running'"
                " AND NOT EXISTS (SELECT FROM jobs j WHERE j.agent = c.agent AND j.case_id = c.id)",
                [self._agent, self._release],
            ).fetchall()
        for case in lost:
            self._settle(case["id"])

    # What callers do

    def start(
        self, given: dict[str, Any], first_step: str, asked: Asked = NOBODY
    ) -> dict[str, Any]:
        def accept(db: Connection[DictRow]) -> dict[str, Any]:
            self._check_open(db, "open")
            case = uuid4().hex
            db.execute(
                "INSERT INTO cases (agent, id, status, step, release, client)"
                " VALUES (%s, %s, 'running', %s, %s, %s)",
                [self._agent, case, first_step, self._release, asked.client],
            )
            self._add_job(db, case, "start", given, None)
            self._note(db, "case.started", case, client=asked.client)
            return self._accepted(case, first_step)

        return self._once(asked, accept)

    def answer(self, case: str, answer: str, asked: Asked = NOBODY) -> dict[str, Any]:
        def check(state: Any) -> None:
            allowed = _answers(state.interrupts[0].response_schema)
            if answer not in allowed:
                raise Refused(422, f"the answer must be one of: {', '.join(sorted(allowed))}")

        def keep(db: Connection[DictRow], step: str, state: Any) -> None:
            shown = state.interrupts[0].value
            who = (self._agent, self._release, case, step, answer, shown, asked.client)
            approvals.record(db, *who)
            self._note(db, "question.answered", case, step=step, answer=answer, client=asked.client)

        return self._go_on(case, "paused", "answer", answer, check, asked, keep)

    def retry(self, case: str, asked: Asked = NOBODY) -> dict[str, Any]:
        """Run the step a case failed in once more."""

        def keep(db: Connection[DictRow], step: str, state: Any) -> None:
            self._note(db, "case.retried", case, step=step, client=asked.client)

        return self._go_on(case, "failed", "retry", None, lambda state: None, asked, keep)

    def cancel(self, case: str, asked: Asked = NOBODY) -> dict[str, Any]:
        """Stop a case for good. A step that is under way is finished first."""

        def accept(db: Connection[DictRow]) -> dict[str, Any]:
            self._check_open(db, "open", "draining")
            row = self._lock(db, case)
            if row["status"] == "running":
                self._change(db, case, cancel_requested=True)
                self._note(db, "cancel.requested", case, client=asked.client)
                return {**self._accepted(case, row["step"]), "cancelling": True}
            if row["step"] is not None:
                self._change(db, case, status="cancelled", step=None)
                self._tell(db, case)
                self._note(db, "case.cancelled", case, client=asked.client)
            elif row["status"] != "cancelled":
                raise Refused(409, f"the case is {row['status']} and cannot be cancelled")
            return {**self._accepted(case, None), "status": "cancelled"}

        return self._once(asked, accept)

    def get(self, case: str, check_mine: bool = True) -> dict[str, Any]:
        with self._pool.connection() as db:
            found = db.execute(
                "SELECT id, status, step, release, cancel_requested, reason, result"
                " FROM cases WHERE agent = %s AND id = %s",
                [self._agent, case],
            ).fetchone()
        if found is None:
            raise Refused(404, "there is no such case")
        extra = {"cancelling": "cancel_requested", "reason": "reason", "result": "result"}
        columns = {name: found.pop(column) for name, column in extra.items()}
        shown = {"running": "cancelling", "failed": "reason", "finished": "result"}
        if (name := shown.get(found["status"])) and columns[name]:
            found[name] = columns[name]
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

    def known(self, case: str) -> list[dict[str, Any]]:
        """What the case knew from the context store at each step, oldest first."""
        self.get(case, check_mine=False)
        with self._pool.connection() as db:
            rows = db.execute(
                "SELECT step, release, snapshot FROM context_snapshots"
                " WHERE agent = %s AND case_id = %s ORDER BY number, step",
                [self._agent, case],
            ).fetchall()
        return [{"step": r["step"], "release": r["release"], **r["snapshot"]} for r in rows]

    # What the workers do

    def work(self) -> bool:
        """Do the oldest job that nobody holds. False if there is none.

        If this fails unexpectedly, the job is free again once its lease runs out.
        """
        with self._pool.connection() as db:
            job = db.execute(
                "UPDATE jobs SET attempts = attempts + 1, owner = %s,"
                " lease_until = clock_timestamp() + make_interval(secs => %s)"
                " WHERE id = (SELECT id FROM jobs WHERE agent = %s AND release = %s"
                "   AND (lease_until IS NULL OR lease_until < clock_timestamp())"
                "   ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)"
                " RETURNING id, case_id, input, kind, checkpoint, trace, attempts, (SELECT client"
                "   FROM cases c WHERE c.agent = jobs.agent AND c.id = jobs.case_id) AS client",
                [self._owner, self._lease, self._agent, self._release],
            ).fetchone()
        if job is None:
            return False
        case, lease = job["case_id"], Lease(job["id"], job["attempts"])
        if lease.attempt > 1:
            log.warning("case %s was left behind: attempt %d", case, lease.attempt)
        self._busy[lease] = (case, time.monotonic())
        try:
            # Whoever started the case, and not who answered a question or tried again.
            reader = asking_for(job["client"] or "")
            with holding(lease), keeping(self._keep_snapshot), reader:
                is_hopeless = lease.attempt > MAX_ATTEMPTS
                self._settle(case, "WorkerLost" if is_hopeless else self._run(job), lease)
        except LeaseLost:
            log.warning("case %s went on without this worker, which was too slow", case)
        finally:
            self._busy.pop(lease, None)
        return True

    def work_until(self, stopping: threading.Event) -> None:
        while not stopping.is_set():
            try:
                if self.work():
                    continue
            except Exception:
                log.exception("a job could not be done, and will be tried again")
            # A new job wakes a worker at once.
            self._waiting.acquire(timeout=1)

    def renew(self) -> None:
        """Keep the jobs that this process is working on, except those that take too long."""
        for lease, (case, since) in list(self._busy.items()):
            if time.monotonic() - since > self._limits.max_seconds:
                self._give_up(case, lease)
        if held := list(self._busy):
            with self._pool.connection() as db:
                db.execute(
                    "UPDATE jobs SET lease_until = clock_timestamp() + make_interval(secs => %s)"
                    " FROM unnest(%s::bigint[], %s::int[]) AS held (job, attempt)"
                    " WHERE id = held.job AND attempts = held.attempt",
                    [self._lease, [each.job for each in held], [each.attempt for each in held]],
                )

    def renew_until(self, stopping: threading.Event) -> None:
        while not stopping.wait(self._lease / 3):
            try:
                self.renew()
            except Exception:
                log.exception("the leases could not be renewed")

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
            self._note(db, "release.opened", None, after=after if current == after else None)

    def is_over(self) -> bool:
        """Whether this release has been replaced and has no case left to finish."""
        with self._pool.connection() as db, db.transaction():
            state = self._states(db)[self._release]
            if state == "draining" and not self._unfinished(db, self._release):
                self._set_state(db, self._release, "retired")
                return True
            return state == "retired"

    # Inside

    def _once(
        self, asked: Asked, accept: Callable[[Connection[DictRow]], dict[str, Any]]
    ) -> dict[str, Any]:
        """Carry out a request, or give the first answer again if it has been carried out before.

        The key is saved together with what the request changes, so there is never one without the
        other. A second request with the same key waits here until the first is through.
        """
        with self._pool.connection() as db, db.transaction():
            if asked.key is None:
                answer = accept(db)
            else:
                mine = [self._agent, asked.client, asked.key]
                is_new = db.execute(
                    "INSERT INTO idempotency_keys (agent, client, key, content)"
                    " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING key",
                    [*mine, asked.content],
                ).fetchone()
                where = " WHERE agent = %s AND client = %s AND key = %s"
                if not is_new:
                    saved = db.execute(
                        "SELECT content, answer FROM idempotency_keys" + where, mine
                    ).fetchone()
                    assert saved is not None
                    if saved["content"] != asked.content:
                        reason = "this Idempotency-Key was used for another request"
                        raise Refused(409, reason, "key_reused")
                    found: dict[str, Any] = saved["answer"]
                    return found
                answer = accept(db)
                db.execute("UPDATE idempotency_keys SET answer = %s" + where, [Json(answer), *mine])
        self._waiting.release()
        return answer

    def _go_on(
        self,
        case: str,
        status: LiteralString,
        kind: LiteralString,
        given: Any,
        check: Callable[[Any], None],
        asked: Asked,
        keep: Callable[[Connection[DictRow], str, Any], None],
    ) -> dict[str, Any]:
        """Accept a job for a waiting case, so that nobody else can move it."""
        # Before the transaction, which would otherwise hold one connection and wait for another.
        with self._pool.connection() as db:
            seen = db.execute(
                "SELECT updated_at FROM cases WHERE agent = %s AND id = %s", [self._agent, case]
            ).fetchone()
        state = self._graph.get_state(_config(case))

        def accept(db: Connection[DictRow]) -> dict[str, Any]:
            self._check_open(db, "open", "draining")
            row = self._lock(db, case)
            if row["step"] is not None:  # Any release can say that a case is over.
                self._check_mine(row)
            if row["status"] != status:
                raise Refused(409, f"the case is {row['status']}, not {status}")
            step = row["step"]
            if step is None:
                raise Refused(409, "the case stopped before anything was saved: start a new one")
            if seen is None or row["updated_at"] != seen["updated_at"]:
                # It may wait at another question by now, which nobody has answered.
                raise Refused(409, "the case has just changed: look at it again")
            if not self._sees(state, step):
                # Resuming anyway would change nothing and report the case as finished.
                raise Refused(409, f'release {self._release} does not know the step "{step}"')
            check(state)
            self._change(db, case, status="running", reason=None)
            self._add_job(db, case, kind, given, _checkpoint(state))
            keep(db, step, state)
            return self._accepted(case, step)

        return self._once(asked, accept)

    def _accepted(self, case: str, step: str | None) -> dict[str, Any]:
        return {"id": case, "status": "running", "step": step, "release": self._release}

    def _add_job(
        self,
        db: Connection[DictRow],
        case: str,
        kind: LiteralString,
        given: Any,
        checkpoint: str | None,
    ) -> None:
        db.execute(
            "INSERT INTO jobs (agent, case_id, release, kind, input, checkpoint, trace)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [self._agent, case, self._release, kind, Jsonb(given), checkpoint, traceparent()],
        )

    def _lock(self, db: Connection[DictRow], case: str) -> DictRow:
        row = db.execute(
            "SELECT status, step, release, updated_at, cancel_requested FROM cases"
            " WHERE agent = %s AND id = %s FOR UPDATE",
            [self._agent, case],
        ).fetchone()
        if row is None:
            raise Refused(404, "there is no such case")
        return row

    def _change(self, db: Connection[DictRow], case: str, **values: Any) -> None:
        columns = sql.SQL(", ").join(
            sql.SQL("{} = %s").format(sql.Identifier(name)) for name in values
        )
        db.execute(
            sql.SQL(
                "UPDATE cases SET {}, updated_at = clock_timestamp() WHERE agent = %s AND id = %s"
            ).format(columns),
            [*values.values(), self._agent, case],
        )

    def _note(self, db: Connection[DictRow], kind: str, case: str | None, **about: Any) -> None:
        """Add to the audit log. The last thing in a transaction, because others wait for it."""
        audit.write(db, self._agent, kind, self._release, case=case, **about)

    def _tell(self, db: Connection[DictRow], case: str) -> None:
        """Write down that the case has changed, for the router to send to whoever started it.

        No data of the case, only that it is worth a look.
        """
        db.execute(
            "INSERT INTO callback_outbox (agent, client, event)"
            " SELECT c.agent, c.client, jsonb_build_object("
            "   'id', gen_random_uuid(), 'type', 'case.' || c.status, 'case', c.id,"
            "   'status', c.status, 'step', c.step, 'release', c.release, 'at', c.updated_at)"
            " FROM cases c JOIN callbacks b ON b.agent = c.agent AND b.client = c.client"
            " WHERE c.agent = %s AND c.id = %s",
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

    def _run(self, job: DictRow) -> str | None:
        """Take a case as far as it goes. Gives the kind of error if a step fails."""
        case = job["case_id"]
        try:
            with request_trace(
                "case", job["trace"], {"agent.case": case, "agent.release": self._release}
            ):
                state = self._graph.get_state(_config(case))
                given: Any = None
                if _checkpoint(state) == job["checkpoint"]:
                    answer = job["kind"] == "answer"
                    given = Command(resume=job["input"]) if answer else job["input"]
                elif state.interrupts or not _next(state):
                    # An earlier process got this far. The answer was for an earlier question.
                    return None
                if self._is_cancelled(case):
                    return None
                taken = max(0, (state.metadata or {}).get("step", 0))
                self._check_steps(case, taken)
                with counting(self._tokens_left(case), lambda n: self._spend(case, n)):
                    for update in self._graph.stream(
                        given, _config(case), stream_mode="updates", durability="sync"
                    ):
                        # The next step has not begun yet.
                        if self._is_cancelled(case):
                            break
                        if "__interrupt__" not in update:
                            taken += 1
                            self._check_steps(case, taken)
        except LeaseLost:
            raise
        except Exception as error:
            # The error may quote personal data, so callers only learn what kind it is.
            log.exception("case %s failed", case)
            return type(error).__name__
        return None

    def _check_steps(self, case: str, taken: int) -> None:
        if taken >= self._limits.max_steps and _next(self._graph.get_state(_config(case))):
            raise StepLimit(f"{taken} steps")

    def _tokens_left(self, case: str) -> int:
        with self._pool.connection() as db:
            row = db.execute(
                "SELECT tokens FROM cases WHERE agent = %s AND id = %s", [self._agent, case]
            ).fetchone()
        return self._limits.max_tokens - (row["tokens"] if row else 0)

    def _spend(self, case: str, tokens: int) -> None:
        """Without a look at the lease: a slow worker has used them as well."""
        with self._pool.connection() as db:
            db.execute(
                "UPDATE cases SET tokens = tokens + %s WHERE agent = %s AND id = %s",
                [tokens, self._agent, case],
            )

    def _give_up(self, case: str, lease: Lease) -> None:
        """Fail a case whose step hangs. A thread cannot be stopped, but it can lose its job."""
        self._busy.pop(lease, None)
        with self._pool.connection() as db:
            taken = db.execute(
                "UPDATE jobs SET attempts = attempts + 1 WHERE id = %s AND attempts = %s"
                " RETURNING attempts",
                [lease.job, lease.attempt],
            ).fetchone()
        if taken is not None:
            log.warning("case %s worked for too long", case)
            self._settle(case, TimeLimit.__name__, Lease(lease.job, taken["attempts"]))

    def _keep_snapshot(self, case: str, step: str, number: int, snapshot: Snapshot) -> None:
        """If the step runs again after a crash, what it saw then replaces this."""
        lease = held()
        with self._pool.connection() as db, db.transaction():
            if lease is not None:
                lease.check(db.cursor())
            db.execute(
                "INSERT INTO context_snapshots (agent, case_id, step, number, release, snapshot)"
                " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (agent, case_id, number, step)"
                " DO UPDATE SET release = excluded.release, snapshot = excluded.snapshot",
                [self._agent, case, step, number, self._release, Jsonb(snapshot)],
            )

    def _is_cancelled(self, case: str) -> bool:
        with self._pool.connection() as db:
            row = db.execute(
                "SELECT cancel_requested FROM cases WHERE agent = %s AND id = %s",
                [self._agent, case],
            ).fetchone()
        return bool(row and row["cancel_requested"])

    def _settle(self, case: str, reason: str | None = None, lease: Lease | None = None) -> None:
        """Write down where a case has stopped, and that its job is done."""
        state = self._graph.get_state(_config(case))
        ahead = _next(state)
        step = ahead[0] if ahead else None
        result = None
        if state.interrupts:
            status = "paused"
        elif ahead:
            status = "failed"
        elif state.values:
            status = "finished"
            result = {name: state.values[name] for name in self._results if name in state.values}
        else:
            status = "failed"
        with self._pool.connection() as db, db.transaction():
            if lease is not None:
                lease.check(db.cursor())
            row = self._lock(db, case)
            if row["status"] != "running":
                return  # Two processes started together, and the other one has seen to it.
            if row["cancel_requested"] and status != "finished":
                status, step, reason = "cancelled", None, None
            self._change(db, case, status=status, step=step, reason=reason, result=Jsonb(result))
            db.execute("DELETE FROM jobs WHERE agent = %s AND case_id = %s", [self._agent, case])
            self._tell(db, case)
            self._note(db, f"case.{status}", case, step=step, reason=reason)

    @staticmethod
    def _sees(state: Any, step: str | None) -> bool:
        return step in _next(state)


def _next(state: Any) -> list[str]:
    """The steps a case goes on with. Empty only if it is over.

    LangGraph saves the result of a step before the checkpoint that follows. In between, its own
    "next" is empty as well, although nothing after that step has happened.
    """
    return list(state.next) or [task.name for task in state.tasks]


def _answers(schema: dict[str, Any]) -> list[str]:
    """An approval with a single answer has a "const" instead of a list."""
    return list(schema.get("enum") or [schema["const"]])


def _config(case: str) -> RunnableConfig:
    return {"configurable": {"thread_id": case}}


def _checkpoint(state: Any) -> str | None:
    found: str | None = state.config["configurable"].get("checkpoint_id")
    return found
