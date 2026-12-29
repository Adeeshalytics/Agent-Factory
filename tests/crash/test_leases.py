"""Workers that are slow, stuck or fatal, but not dead."""

import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from runtime.service.cases import MAX_ATTEMPTS
from runtime.service.store import Pool
from tests.service.test_service import Running, agent, expire, pool

__all__ = ["agent", "pool"]


@pytest.fixture
def pair(pool: Pool, agent: str) -> tuple[Running, Running]:
    """Two processes of the same release."""
    first, second = Running(pool, agent), Running(pool, agent)
    first.cases.open()
    return first, second


@pytest.fixture
def background() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(2) as threads:
        yield threads


def wait_for(condition: Any) -> None:
    end = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_two_processes_share_the_cases(pair: tuple[Running, Running]) -> None:
    first, second = pair
    cases = [first.http.post("/v1/cases", json={"alert_id": "alert-1"}).json() for _ in range(6)]

    did = [each.cases.work() for each in (first, second, first, second, first, second, first)]

    assert did == [True] * 6 + [False]
    assert {second.cases.get(case["id"])["status"] for case in cases} == {"paused"}


def test_a_worker_that_wakes_up_late_changes_nothing(
    pool: Pool, agent: str, pair: tuple[Running, Running], background: ThreadPoolExecutor
) -> None:
    slow, quick = pair
    asleep, wake = threading.Event(), threading.Event()
    read = slow.bank.get_transactions

    def sleep(*, alert_id: str) -> Any:
        asleep.set()
        assert wake.wait(20)
        return read(alert_id=alert_id)

    slow.bank.get_transactions = sleep  # type: ignore[method-assign]
    case = slow.http.post("/v1/cases", json={"alert_id": "alert-1"}).json()["id"]
    late = background.submit(slow.cases.work)
    assert asleep.wait(10)
    expire(pool, agent)
    quick.work()
    assert quick.cases.get(case)["status"] == "paused"
    before = quick.cases.record(case)

    wake.set()
    assert late.result(20) is True

    # An old checkpoint saved now would have sent the case back to its first step.
    assert quick.cases.record(case) == before
    assert quick.answer(case).json()["status"] == "finished"


def test_a_worker_that_wakes_up_after_its_write_opens_no_second_case(
    pool: Pool, agent: str, pair: tuple[Running, Running], background: ThreadPoolExecutor
) -> None:
    slow, quick = pair
    case = slow.pause()
    slow.bank.hold.clear()
    slow.http.post(f"/v1/cases/{case}/decision", json={"answer": "escalate"})
    late = background.submit(slow.cases.work)
    wait_for(lambda: slow.bank.keys)
    expire(pool, agent)
    quick.work()
    done = quick.cases.get(case)

    slow.bank.hold.set()
    assert late.result(20) is True

    assert quick.cases.get(case) == done
    assert done["status"] == "finished"
    # The bank recognises the second call by its key.
    assert slow.bank.keys == quick.bank.keys


def test_a_long_step_keeps_its_lease(
    pair: tuple[Running, Running], background: ThreadPoolExecutor
) -> None:
    slow, idle = pair
    slow.cases._lease = 0.6
    case = slow.pause()
    slow.bank.hold.clear()
    slow.http.post(f"/v1/cases/{case}/decision", json={"answer": "escalate"})
    stopping = threading.Event()
    renewing = background.submit(slow.cases.renew_until, stopping)
    working = background.submit(slow.cases.work)
    wait_for(lambda: slow.bank.keys)
    try:
        end = time.monotonic() + 2.5
        while time.monotonic() < end:
            assert idle.cases.work() is False
            time.sleep(0.05)
    finally:
        slow.bank.hold.set()
        working.result(20)
        stopping.set()
        renewing.result(20)
    assert idle.cases.get(case)["status"] == "finished"
    assert idle.bank.keys == []


def test_a_job_that_brings_down_every_worker_is_given_up(
    pool: Pool, agent: str, pair: tuple[Running, Running], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = pair
    case = first.pause()
    first.bank.fail = True
    assert first.answer(case).json()["status"] == "failed"
    first.bank.fail = False
    first.http.post(f"/v1/cases/{case}/retry")

    def die(*_: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(first.cases, "_run", die)
        for _ in range(MAX_ATTEMPTS):
            with pytest.raises(KeyboardInterrupt):
                first.cases.work()
            expire(pool, agent)
        assert first.cases.work() is True
    given_up = second.cases.get(case)
    assert (given_up["status"], given_up["reason"]) == ("failed", "WorkerLost")

    # Somebody has mended it.
    assert second.retry(case).json()["status"] == "finished"
