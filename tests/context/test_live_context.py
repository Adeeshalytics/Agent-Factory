"""The fraud agent and the context store with everything behind it, all in Docker.

Needs: REFRESH_SECONDS=5 docker compose --profile context up -d --build --wait
"""

import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from tests.apply.live import Demo, demo, docker, sanctions

__all__ = ["demo", "sanctions"]

STORE = "http://127.0.0.1:58003"
LINEAGE = "http://127.0.0.1:58095/api/v1"
JOBS = "agentfactory-context-jobs-1"
BAD = """
from confluent_kafka import Producer
sender = Producer({"bootstrap.servers": "kafka:9092"})
for _ in range(6):
    sender.produce("transactions", b"not a payment", partition=0)
assert sender.flush(10) == 0
"""


def store(*command: str) -> str:
    return docker("exec", JOBS, ".venv/bin/python", "-m", "context_store", *command)


def live(customer: str) -> dict[str, Any]:
    answer = httpx.post(f"{STORE}/read", json={"customer_id": customer}, timeout=10)
    found: dict[str, Any] = answer.raise_for_status().json()["features"]
    return found


def moment() -> str:
    """The time that the live values are true for."""
    return str(live("customer-5")["txn_count_24h"]["event_time"])


def wait_until(is_true: Callable[[], bool], what: str) -> None:
    end = time.monotonic() + 60
    while not is_true():
        assert time.monotonic() < end, f"waited a minute for this: {what}"
        time.sleep(1)


def moves_on() -> None:
    before = moment()
    wait_until(lambda: moment() > before, "newer values")


def stands_still() -> None:
    # What was under way when it stopped may still come through.
    time.sleep(7)
    before = moment()
    time.sleep(12)
    assert moment() == before


@pytest.fixture(autouse=True)
def fast() -> Iterator[None]:
    settings = docker("inspect", JOBS, "--format={{.Config.Env}}")
    assert "REFRESH_SECONDS=5 " in settings, __doc__
    yield


def values(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {name: each["value"] for name, each in snapshot["features"].items()}


def test_a_past_decision_keeps_its_figures_and_leads_back_to_the_raw_data(demo: Demo) -> None:
    demo.alert = "alert-3"
    demo.environment["CONTEXT_STORE_URL"] = "http://context-store:8000"
    demo.release()
    demo.plan()
    first = demo.apply()
    assert first.exit_code == 0, first.output
    assert "note:" not in first.stdout

    old = demo.start()
    asked = demo.analyst.get(f"/v1/cases/{old}").json()["question"]["context"]
    assert not any("unusable" in each for each in asked["features"].values()), asked
    before = values(asked)

    store("pay", "customer-3", "7000", "FR", f"device-{time.time_ns()}")
    count = before["txn_count_24h"]
    wait_until(lambda: live("customer-3")["txn_count_24h"]["value"] == count + 1, "the new payment")
    assert live("customer-3")["new_device"]["value"] is True

    demo.answer(old, "clear")
    [known] = demo.analyst.get(f"/v1/cases/{old}/context").json()["snapshots"]
    assert values(known) == before
    assert known["taken_at"] == asked["taken_at"]
    new = demo.start()
    [now] = demo.analyst.get(f"/v1/cases/{new}/context").json()["snapshots"]
    assert values(now)["txn_count_24h"] == count + 1
    assert values(now)["new_device"] is True

    # From the decision to the calculation, and from there to the raw files.
    run = known["features"]["avg_amount_30d"]["run"]
    found = httpx.get(f"{LINEAGE}/jobs/runs/{run}").raise_for_status().json()
    assert found["state"] == "COMPLETED"
    asked_for: dict[str, str | int] = {"nodeId": "dataset:context:customer_features", "depth": 20}
    graph = httpx.get(f"{LINEAGE}/lineage", params=asked_for).raise_for_status().json()["graph"]
    names = {node["id"] for node in graph}
    assert "job:context:compute_features" in names
    assert "dataset:context:raw/transactions/history" in names
    assert "dataset:context:raw/transactions/live" in names

    # Without the store, a case goes on and says what it does not know.
    docker("stop", "--time=5", "agentfactory-context-store-1")
    try:
        alone = demo.start()
        question = demo.analyst.get(f"/v1/cases/{alone}").json()["question"]
        reasons = {each["unusable"] for each in question["context"]["features"].values()}
        assert reasons == {"the context store does not answer"}
        assert demo.answer(alone, "clear")["status"] == "finished"
        again = demo.apply()
        assert again.exit_code == 0, again.output
        assert "note: the context store does not answer" in again.stdout
    finally:
        docker("start", "agentfactory-context-store-1")
        wait_until(is_up, "the context store")


def is_up() -> bool:
    try:
        return httpx.get(f"{STORE}/health", timeout=2).is_success
    except httpx.HTTPError:
        return False


def test_when_the_events_stop_the_figures_grow_old_instead_of_looking_new() -> None:
    moves_on()
    docker("stop", "--time=20", "agentfactory-kafka-1")
    try:
        stands_still()
    finally:
        docker("start", "agentfactory-kafka-1")
    moves_on()


def test_a_batch_of_bad_events_holds_the_figures_back_until_somebody_decides() -> None:
    assert store("batches").strip() == "no batch is stopped"
    moves_on()
    docker("exec", JOBS, ".venv/bin/python", "-c", BAD)
    wait_until(lambda: "not JSON" in store("batches"), "the stopped batch")
    [line] = store("batches").splitlines()
    try:
        stands_still()
    finally:
        store("drop", line.split()[0])
    assert store("batches").strip() == "no batch is stopped"
    moves_on()


def test_the_agent_was_built_for_the_features_that_the_store_has() -> None:
    offered = httpx.get(f"{STORE}/features").json()["features"]
    with open("agents/fraud-triage/features.json", encoding="utf-8") as saved:
        assert json.load(saved)["features"] == sorted(offered, key=lambda each: each["name"])
