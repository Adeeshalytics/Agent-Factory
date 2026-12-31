import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from context_store.checks import check

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
GOOD = {
    "id": "t-1",
    "customer_id": "customer-1",
    "amount": 12.5,
    "country": "GB",
    "device_id": "phone",
    "occurred_at": "2026-06-01T11:00:00+00:00",
}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"id": None}, "id is missing"),
        ({"customer_id": 7}, "customer_id is not an id"),
        ({"amount": "12.5"}, "amount is not an amount"),
        ({"amount": True}, "amount is not an amount"),
        ({"amount": 0}, "amount is not an amount"),
        ({"amount": float("nan")}, "amount is "),
        ({"amount": float("inf")}, "amount is not an amount"),
        ({"country": "England"}, "country is not a country code"),
        ({"occurred_at": "yesterday"}, "occurred_at is not a past time"),
        ({"occurred_at": "2026-06-01T11:00:00"}, "occurred_at is not a past time"),
        ({"occurred_at": "2026-06-02T11:00:00+00:00"}, "occurred_at is not a past time"),
    ],
)
def test_a_bad_row_is_kept_apart_with_its_reason(change: dict[str, Any], reason: str) -> None:
    line = json.dumps({**GOOD, **change})
    done = check([json.dumps(GOOD), line], NOW)
    assert [row["id"] for row in done.good] == ["t-1"]
    [(number, said, content)] = done.bad
    assert (number, content) == (2, line)
    assert said.startswith(reason)


def test_what_is_no_payment_at_all_is_bad() -> None:
    done = check(["{", "[]", "", json.dumps(GOOD)], NOW)
    assert [(n, why) for n, why, _ in done.bad] == [
        (1, "not JSON"),
        (2, "not a payment"),
        (3, "not JSON"),
    ]
    assert done.good[0]["occurred_at"] == NOW - timedelta(hours=1)


def test_an_empty_batch_is_fine() -> None:
    assert check([], NOW).good == [] and not check([], NOW).is_stopped


@pytest.mark.parametrize(
    ("bad", "good", "stopped"), [(4, 0, False), (5, 45, False), (5, 44, True), (6, 0, True)]
)
def test_a_batch_with_too_many_bad_rows_is_stopped(bad: int, good: int, stopped: bool) -> None:
    assert check(["?"] * bad + [json.dumps(GOOD)] * good, NOW).is_stopped is stopped
