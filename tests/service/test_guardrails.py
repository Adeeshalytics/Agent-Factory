"""Limits of a case, and the audit log."""

from concurrent.futures import ThreadPoolExecutor
from threading import Thread
from typing import Any

import httpx
import psycopg
import pytest
from langgraph.graph import START
from typer.testing import CliRunner

from forge.apply.agent import RunningAgent
from forge.cli import app
from runtime.limits import Limits
from runtime.service.audit import BrokenChain, Chain, read
from runtime.service.store import Pool
from tests.attacks.world import Attacked, tampered
from tests.service.test_service import agent, pool
from tests.service.test_side_by_side import World, world

__all__ = ["agent", "pool", "world"]


def outcome(attacked: Attacked, case: str) -> tuple[str, str | None]:
    found = attacked.cases.get(case)
    return found["status"], found.get("reason")


def steps(attacked: Attacked, case: str) -> int:
    done = [each for each in attacked.cases.record(case) if each["wrote"]]
    return len(done) - 1  # What the case was given comes first.


def let_time_pass(attacked: Attacked) -> None:
    """Much time passes in a step, and the thread that keeps the leases looks at it."""
    for lease, (case, since) in attacked.cases._busy.items():
        attacked.cases._busy[lease] = (case, since - 1000)
    keeper = Thread(target=attacked.cases.renew)
    keeper.start()
    keeper.join()


# Limits


def test_a_case_that_goes_round_and_round_is_stopped(pool: Pool) -> None:
    ways = {
        START: "gather_context",
        "gather_context": "check_sanctions",
        "check_sanctions": "gather_context",
    }
    attacked = Attacked(pool, build=tampered(ways), limits=Limits(max_steps=6))
    case = attacked.start()
    assert outcome(attacked, case) == ("failed", "StepLimit")
    assert steps(attacked, case) == 6

    # Trying again does not give it more steps.
    attacked.cases.retry(case)
    attacked.work()
    assert outcome(attacked, case) == ("failed", "StepLimit")
    assert steps(attacked, case) == 6


def test_steps_count_over_a_pause_and_the_last_one_is_allowed(pool: Pool) -> None:
    # Five steps from the start to the bank.
    for limit, expected in ((5, "finished"), (4, "failed")):
        attacked = Attacked(pool, limits=Limits(max_steps=limit))
        assert attacked.answer(attacked.start(), "escalate")["status"] == expected
        assert len(attacked.writes) == (expected == "finished")


def test_a_case_cannot_use_more_tokens_than_it_has(pool: Pool) -> None:
    attacked = Attacked(pool, limits=Limits(max_tokens=100))
    case = attacked.start()
    assert outcome(attacked, case) == ("failed", "TokenLimit")

    attacked = Attacked(pool)
    case = attacked.start()
    assert outcome(attacked, case) == ("paused", None)
    left = attacked.cases._tokens_left(case)
    assert 0 < left < 8000
    attacked.cases._spend(case, 10)
    assert attacked.cases._tokens_left(case) == left - 10


def test_a_step_that_hangs_loses_the_case_and_a_retry_goes_on(pool: Pool) -> None:
    attacked = Attacked(pool, limits=Limits(max_seconds=60))

    def hang() -> Any:
        let_time_pass(attacked)
        return {"customer": {"id": "c-1", "name": "Ann Example"}}

    attacked.servers.says["get_customer"] = hang
    case = attacked.start()
    assert outcome(attacked, case) == ("failed", "TimeLimit")
    assert not attacked.cases._busy

    attacked.servers.says["get_customer"] = {"customer": {"id": "c-1", "name": "Ann Example"}}
    attacked.cases.retry(case)
    attacked.work()
    assert outcome(attacked, case) == ("paused", None)


def test_a_write_that_was_cut_off_by_the_clock_is_repeated_with_its_key(pool: Pool) -> None:
    attacked = Attacked(pool, limits=Limits(max_seconds=60))
    case = attacked.start()

    def hang() -> Any:
        let_time_pass(attacked)
        return {"case_ref": "case-1"}

    attacked.servers.says["open_case"] = hang
    assert attacked.answer(case, "escalate")["reason"] == "TimeLimit"
    attacked.servers.says["open_case"] = {"case_ref": "case-1"}
    attacked.cases.retry(case)
    attacked.work()
    assert attacked.cases.get(case)["result"]["case_ref"] == "case-1"
    first, second = attacked.writes
    assert first == second


# The audit log


def test_nobody_can_change_an_event_or_an_approval(pool: Pool) -> None:
    attacked = Attacked(pool)
    attacked.answer(attacked.start(), "escalate")
    for table in ("audit_events", "approvals"):
        for change in (f"UPDATE {table} SET agent = 'x'", f"DELETE FROM {table}"):
            with pool.connection() as db, pytest.raises(psycopg.errors.RaiseException):
                db.execute(change)
        with pool.connection() as db, pytest.raises(psycopg.Error):
            db.execute(f"TRUNCATE {table} CASCADE")


def test_whoever_gets_around_that_breaks_the_chain(pool: Pool) -> None:
    attacked = Attacked(pool)
    attacked.answer(attacked.start(), "escalate")
    with pool.connection() as db:
        events = read(db, attacked.agent)
    chain = Chain()
    chain.follow(events)
    assert chain.number == len(events) > 5

    other = events[3] | {"event": events[3]["event"].replace("escalate", "clear")}
    assert other != events[3]
    for broken, found in (
        ([*events[:3], other, *events[4:]], "event 4 is not what was written"),
        ([*events[:3], *events[4:]], "event 4 is missing"),
        (events[1:], "event 1 is missing"),
        ([events[0], events[2] | {"number": 2}, *events[3:]], "event 2 is not"),
    ):
        with pytest.raises(BrokenChain, match=found):
            Chain().follow(broken)


def test_many_events_at_once_make_one_chain(pool: Pool) -> None:
    attacked = Attacked(pool)
    with ThreadPoolExecutor(4) as many:
        list(many.map(lambda _: attacked.cases.start({"alert_id": "a"}, "x"), range(20)))
    with pool.connection() as db:
        events = read(db, attacked.agent)
    chain = Chain()
    chain.follow(events)
    assert chain.number == 21


def test_forge_audit(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    case = world.start().json()["id"]
    world.answer(case)

    def connect(url: str, sign_in: Any) -> RunningAgent:
        found = RunningAgent.__new__(RunningAgent)
        found.url = url

        def send(method: str, path: str, body: Any = None) -> httpx.Response:
            answer: httpx.Response = world.http.request(method, path)
            return answer

        monkeypatch.setattr(found, "_send", send)
        return found

    monkeypatch.setattr("forge.cli.RunningAgent", connect)
    monkeypatch.setattr("forge.cli.from_environment", lambda: None)
    run = CliRunner().invoke

    done = run(app, ["audit", "http://agent", "--case", case])
    assert done.exit_code == 0, done.output
    assert "question.answered" in done.stdout and "client bank" in done.stdout
    end = done.stdout.split()[-1]
    world.start()
    assert run(app, ["audit", "http://agent", "--expect", end]).exit_code == 0
    done = run(app, ["audit", "http://agent", "--expect", f"999:{'0' * 64}"])
    assert done.exit_code == 2 and "no longer has the event" in done.output


def test_only_an_administrator_reads_the_log(world: World) -> None:
    assert world.client("bank", "cases.write cases.approve").get("/admin/audit").status_code == 403


# Callers


def test_whoever_may_only_start_cases_cannot_approve_one(world: World) -> None:
    case = world.start().json()["id"]
    bank = world.client("bank", "cases.write")
    for body in ({"answer": "escalate"}, {"answer": "escalate", "client": "analyst"}):
        assert bank.post(f"/v1/cases/{case}/decision", json=body).status_code == 403
    for given in ("decision", "risk", "case_ref"):
        start = bank.post("/v1/cases", json={"alert_id": "alert-1", given: "escalate"})
        assert start.status_code == 422
    headers = {"Agent-Client": "analyst"}
    path = f"/v1/cases/{case}/decision"
    assert bank.post(path, json={"answer": "escalate"}, headers=headers).status_code == 403
    world.up["1.0.0"].work()
    with world.pool.connection() as db:
        row = db.execute("SELECT 1 FROM approvals WHERE agent = %s", [world.agent]).fetchone()
    assert row is None
    assert world.up["1.0.0"].bank.keys == []
