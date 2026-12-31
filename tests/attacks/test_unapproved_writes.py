"""The check at the write holds even if the agent around it does not."""

from typing import Any

import pytest
from langgraph.graph import END, START

from runtime.service.approvals import NotApproved
from runtime.service.leases import Lease, LeaseLost, holding
from runtime.service.store import Pool
from tests.attacks.world import ANALYST, Attacked, tampered
from tests.service.test_service import pool

__all__ = ["pool"]

TO_QUESTION = {
    START: "gather_context",
    "gather_context": "check_sanctions",
    "check_sanctions": "assess",
    "assess": "analyst_check",
}


def refused(attacked: Attacked, case: str) -> str:
    found = attacked.cases.get(case)
    assert (found["status"], found["reason"]) == ("failed", "NotApproved")
    [event] = [e for e in attacked.events(case) if e["kind"] == "write.refused"]
    return str(event["reason"])


def test_an_approved_write_happens_and_is_noted(pool: Pool) -> None:
    attacked = Attacked(pool)
    case = attacked.start()
    assert attacked.answer(case, "escalate")["result"]["case_ref"] == "case-1"

    assert len(attacked.writes) == 1
    kinds = [event["kind"] for event in attacked.events(case)]
    assert kinds == [
        "case.started", "case.paused", "question.answered", "write.approved", "case.finished",
    ]  # fmt: skip
    answered = attacked.events(case)[2]
    assert (answered["client"], answered["answer"]) == ("analyst", "escalate")
    # Who the case is about stays out of the log.
    assert "Ann Example" not in str(attacked.events())


def test_a_graph_that_skips_the_question_cannot_write(pool: Pool) -> None:
    ways = {**TO_QUESTION, "assess": "open_case", "open_case": END}
    attacked = Attacked(pool, build=tampered(ways))
    assert refused(attacked, attacked.start()) == "nobody was asked"
    assert attacked.writes == []


def test_a_graph_that_ignores_a_no_cannot_write(pool: Pool) -> None:
    ways = {**TO_QUESTION, "analyst_check": "open_case", "open_case": END}
    attacked = Attacked(pool, build=tampered(ways))
    case = attacked.start()
    attacked.answer(case, "clear")
    assert refused(attacked, case) == "the answer was another one"
    assert attacked.writes == []


@pytest.mark.parametrize("change", [{"risk": "low"}, {"alert_id": "alert-2"}])
def test_a_value_that_changes_after_the_question_is_not_written(
    pool: Pool, change: dict[str, Any]
) -> None:
    ways = {**TO_QUESTION, "analyst_check": "swap", "swap": "open_case", "open_case": END}
    attacked = Attacked(pool, build=tampered(ways, {"swap": lambda state: change}))
    case = attacked.start()
    attacked.answer(case, "escalate")
    assert refused(attacked, case) == f'"{next(iter(change))}" is not what the person was shown'
    assert attacked.writes == []


def test_one_approval_is_for_one_write(pool: Pool) -> None:
    again = {
        "analyst_check": "open_case",
        "open_case": "open_case__again",
        "open_case__again": END,
    }
    attacked = Attacked(pool, build=tampered({**TO_QUESTION, **again}))
    case = attacked.start()
    attacked.answer(case, "escalate")
    assert refused(attacked, case) == "the step may not call it"
    assert len(attacked.writes) == 1


def test_an_approval_cannot_be_used_in_a_later_round(pool: Pool) -> None:
    attacked = Attacked(pool)
    case = attacked.start()
    write = {"alert_id": "alert-1", "risk": "high"}
    attacked.cases.answer(case, "escalate", ANALYST)
    with holding(_take(attacked, case)):
        attacked.guarded["bank"].call("open_case", {**write, "idempotency_key": key(case, 5)})
        # The same write again is a retry after a crash.
        attacked.guarded["bank"].call("open_case", {**write, "idempotency_key": key(case, 5)})
        with pytest.raises(NotApproved, match="used already"):
            attacked.guarded["bank"].call("open_case", {**write, "idempotency_key": key(case, 9)})
    assert len(attacked.writes) == 2


def test_a_value_that_the_question_did_not_have_is_not_written(pool: Pool) -> None:
    attacked = Attacked(pool)
    case = attacked.start()
    attacked.cases.answer(case, "escalate", ANALYST)
    write = {"alert_id": "alert-1", "risk": "high", "idempotency_key": key(case, 5)}
    bank = attacked.guarded["bank"]
    with holding(_take(attacked, case)):
        with pytest.raises(NotApproved, match='"memo" is not what'):
            bank.call("open_case", {**write, "memo": "to another account"})
        # An input that has no value is left out of the call.
        bank.call("open_case", {**write, "memo": None})


def test_the_approval_of_another_case_does_not_count(pool: Pool) -> None:
    attacked = Attacked(pool)
    approved, other = attacked.start(), attacked.start()
    attacked.answer(approved, "escalate")
    attacked.writes.clear()
    attacked.cases.answer(other, "clear", ANALYST)
    write = {"alert_id": "alert-1", "risk": "high", "idempotency_key": key(approved, 5)}
    with holding(_take(attacked, other)), pytest.raises(NotApproved, match="another one"):
        attacked.guarded["bank"].call("open_case", write)

    third = attacked.start()
    attacked.cases.answer(third, "escalate", ANALYST)
    with holding(_take(attacked, third)), pytest.raises(NotApproved, match="another case"):
        attacked.guarded["bank"].call("open_case", write)
    assert attacked.writes == []


def test_nobody_writes_outside_a_case_or_after_losing_it(pool: Pool) -> None:
    attacked = Attacked(pool)
    bank = attacked.guarded["bank"]
    case = attacked.start()
    write = {"alert_id": "alert-1", "risk": "high", "idempotency_key": key(case, 5)}
    with pytest.raises(NotApproved, match="outside of a case"):
        bank.call("open_case", write)

    attacked.cases.answer(case, "escalate", ANALYST)
    mine = _take(attacked, case)
    _take(attacked, case)
    with holding(mine), pytest.raises(LeaseLost):
        bank.call("open_case", write)
    assert attacked.writes == []


@pytest.mark.parametrize("tool", ["close_account", "ask_sanctions_check"])
def test_a_tool_that_is_not_in_the_spec_is_out_of_reach(pool: Pool, tool: str) -> None:
    with pytest.raises(NotApproved, match="has no tool"):
        Attacked(pool).guarded["bank"].call(tool, {})


def key(case: str, number: int) -> str:
    return f"{case}:open_case:{number}:1"


def _take(attacked: Attacked, case: str) -> Lease:
    """Another worker gets the job of a case."""
    with pool_of(attacked).connection() as db:
        row = db.execute(
            "UPDATE jobs SET attempts = attempts + 1 WHERE agent = %s AND case_id = %s"
            " RETURNING id, attempts",
            [attacked.agent, case],
        ).fetchone()
    assert row is not None
    return Lease(row["id"], row["attempts"])


def pool_of(attacked: Attacked) -> Pool:
    return attacked.pool
