"""A case remembers what it knew, whatever the context store says later."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fraud_triage.settings import FEATURES

from runtime.context import ContextStore
from runtime.service.app import _feature_problems
from runtime.service.leases import Lease, LeaseLost, holding
from runtime.service.store import Pool
from tests.service.test_service import Bank, Running, pool

__all__ = ["pool"]


class Store(Bank):
    """A bank whose customers have features."""

    figures: dict[str, Any] = {}

    def read_context(self, *, customer_id: str | None) -> Any:
        now = datetime.now(UTC).isoformat()
        versions = {each["name"]: each["version"] for each in FEATURES}
        return {
            name: {"value": value, "event_time": now, "version": versions[name], "run": "run-1"}
            for name, value in self.figures.items()
        }


@pytest.fixture
def running(pool: Pool, monkeypatch: pytest.MonkeyPatch) -> Running:
    monkeypatch.setattr("tests.service.test_service.Bank", Store)
    return Running(pool, f"context-{uuid4().hex}")


def values(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {n: f["value"] for n, f in snapshot["features"].items() if "unusable" not in f}


def test_a_past_decision_shows_its_own_figures_after_the_live_ones_have_changed(
    running: Running,
) -> None:
    Store.figures = {"avg_amount_30d": 41.5, "amount_vs_usual": 120.0, "new_device": False}
    cases = running.cases
    cases.open()
    case = cases.start({"alert_id": "alert-1"}, "gather_context")["id"]
    cases.work()
    asked = cases.get(case)["question"]["context"]
    assert values(asked) == Store.figures
    assert asked["features"]["countries_7d"]["unusable"] == "there is no value"

    before, Store.figures = Store.figures, {"avg_amount_30d": 9000.0}
    assert cases.get(case)["question"]["context"] == asked
    cases.answer(case, "clear")
    cases.work()
    [known] = cases.known(case)
    assert (known["step"], known["release"]) == ("assess", "1.0.0")
    assert values(known) == before
    assert known["taken_at"] == asked["taken_at"]


def test_a_step_that_runs_again_leaves_one_snapshot(running: Running) -> None:
    keep = running.cases._keep_snapshot
    case = uuid4().hex
    keep(case, "assess", 3, {"taken_at": "1"})
    keep(case, "assess", 3, {"taken_at": "2"})
    keep(case, "assess", 7, {"taken_at": "3"})
    with running.cases._pool.connection() as db:
        rows = db.execute(
            "SELECT number, snapshot FROM context_snapshots WHERE case_id = %s ORDER BY number",
            [case],
        ).fetchall()
    assert [(row["number"], row["snapshot"]["taken_at"]) for row in rows] == [(3, "2"), (7, "3")]


def test_a_worker_that_has_lost_its_job_cannot_change_a_snapshot(running: Running) -> None:
    case = uuid4().hex
    running.cases._keep_snapshot(case, "assess", 3, {"taken_at": "right"})
    with holding(Lease(-1, 1)), pytest.raises(LeaseLost):
        running.cases._keep_snapshot(case, "assess", 3, {"taken_at": "wrong"})
    with running.cases._pool.connection() as db:
        row = db.execute(
            "SELECT snapshot FROM context_snapshots WHERE case_id = %s", [case]
        ).fetchone()
    assert row is not None and row["snapshot"] == {"taken_at": "right"}


def offers(*definitions: dict[str, Any]) -> ContextStore:
    answer = httpx.Response(200, json={"features": list(definitions)})
    return ContextStore("http://store", transport=httpx.MockTransport(lambda _: answer))


def test_the_smoke_test_compares_what_the_features_mean(running: Running) -> None:
    from forge.generate.contracts import load_features
    from forge.spec.load import load_spec
    from tests.plan.build import AGENT

    known, _ = load_features(load_spec(AGENT / "agent.yaml"), AGENT)
    lock = running.lock
    assert _feature_problems(offers(*known), lock) == ([], [])

    changed = [{**known[0], "max_age": 1}, *known[2:]]
    problems, notes = _feature_problems(offers(*changed), lock)
    assert problems == [
        'the feature "amount_vs_usual" is not the one this release was built for',
        'the context store has no feature "avg_amount_30d"',
    ]
    assert notes == []
    assert _feature_problems(None, lock)[0] == ["no address is set for the context store"]


def test_a_store_that_is_away_does_not_stop_an_upgrade(running: Running) -> None:
    def fail(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("away")

    store = ContextStore("http://store", transport=httpx.MockTransport(fail))
    problems, notes = _feature_problems(store, running.lock)
    assert problems == [] and "cases know no features" in notes[0]
