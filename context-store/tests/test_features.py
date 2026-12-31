"""Each value is worked out by hand from a short history."""

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from context_store import tables
from context_store.compute import compute
from context_store.lineage import Lineage
from context_store.load import load, settle
from context_store.tables import Db

SERVER = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:55432/agent")
NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
QUIET = Lineage("")


class Memory:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def save(self, name: str, content: bytes) -> None:
        self.files[name] = content

    def read(self, name: str) -> bytes:
        return self.files[name]


@pytest.fixture
def db() -> Iterator[Db]:
    name = f"context_test_{uuid4().hex[:8]}"
    url = make_conninfo(SERVER, dbname=name)
    tables.create_database(url)
    try:
        with tables.connect(url) as db:
            tables.create_tables(db)
            yield db
    finally:
        with psycopg.connect(SERVER, autocommit=True) as server:
            server.execute(f"DROP DATABASE {name} WITH (FORCE)")


def paid(ago: timedelta, amount: float, **more: Any) -> dict[str, Any]:
    return {
        "id": uuid4().hex,
        "customer_id": "c",
        "amount": amount,
        "country": "GB",
        "device_id": "phone",
        "occurred_at": (NOW - ago).isoformat(),
        **more,
    }


def add(db: Db, files: Memory, *rows: dict[str, Any] | str) -> tuple[str, str]:
    name = f"transactions/live/{uuid4().hex}.jsonl"
    lines = [row if isinstance(row, str) else json.dumps(row) for row in rows]
    return name, load(db, files, QUIET, name, "\n".join(lines).encode())


def values(db: Db, at: datetime = NOW) -> dict[str, Any]:
    compute(db, QUIET, at)
    row = db.execute(
        "SELECT amount_vs_usual, avg_amount_30d, countries_7d, new_device, txn_count_24h"
        " FROM customer_features WHERE customer_id = 'c' AND event_time = %s",
        [at],
    ).fetchone()
    return dict(row or {})


DAY, HOUR = timedelta(days=1), timedelta(hours=1)


def test_every_feature_of_a_known_history(db: Db) -> None:
    add(
        db,
        Memory(),
        paid(31 * DAY, 9999, country="US", device_id="old"),
        paid(10 * DAY, 20),
        paid(6 * DAY, 40, country="FR"),
        paid(2 * HOUR, 300, device_id="laptop"),
        paid(HOUR, 1, customer_id="someone-else", country="JP"),
    )
    assert values(db) == {
        "amount_vs_usual": 10.0,  # 300 against (20 + 40) / 2
        "avg_amount_30d": 120.0,
        "countries_7d": 2,
        "new_device": True,
        "txn_count_24h": 1,
    }


def test_nothing_to_compare_with_is_not_zero(db: Db) -> None:
    add(db, Memory(), paid(40 * DAY, 50))
    assert values(db) == {
        "amount_vs_usual": None,
        "avg_amount_30d": None,
        "countries_7d": 0,
        "new_device": True,
        "txn_count_24h": 0,
    }


def test_a_past_moment_does_not_know_what_came_later(db: Db) -> None:
    add(db, Memory(), paid(3 * HOUR, 10), paid(HOUR, 5000))
    assert values(db, NOW - 2 * HOUR)["avg_amount_30d"] == 10
    assert values(db)["avg_amount_30d"] == 2505


def test_a_late_payment_counts_from_now_on_and_changes_no_old_value(db: Db) -> None:
    files, before = Memory(), NOW - HOUR
    add(db, files, paid(3 * HOUR, 10))
    old = values(db, before)
    add(db, files, paid(2 * HOUR, 30))
    assert values(db, before) == old
    assert values(db)["avg_amount_30d"] == 20


def test_a_payment_that_arrives_twice_counts_once(db: Db) -> None:
    files, payment = Memory(), paid(HOUR, 10)
    add(db, files, payment, payment)
    add(db, files, payment)
    assert values(db)["txn_count_24h"] == 1


def test_a_file_that_is_loaded_again_changes_nothing(db: Db) -> None:
    files = Memory()
    name, _ = add(db, files, paid(HOUR, 10), "?")
    assert load(db, files, QUIET, name, files.read(name)) == "loaded"
    [row] = db.execute("SELECT line, reason, content FROM quarantine").fetchall()
    assert row == {"line": 2, "reason": "not JSON", "content": "?"}


@pytest.mark.parametrize(("accept", "count"), [(True, 1), (False, 0)])
def test_a_stopped_batch_holds_the_clock_until_somebody_decides(
    db: Db, accept: bool, count: int
) -> None:
    files = Memory()
    add(db, files, paid(DAY + HOUR, 10))
    tables.move_on(db, NOW - HOUR)
    name, status = add(db, files, paid(HOUR / 2, 10), *["?"] * 5)
    assert status == "stopped"
    tables.move_on(db, NOW)
    # Later batches come in, but nobody may claim to know the customer up to now.
    assert tables.complete_up_to(db) == NOW - HOUR

    assert settle(db, files, QUIET, name, accept)
    assert tables.complete_up_to(db) == NOW
    assert values(db)["txn_count_24h"] == count
    assert not settle(db, files, QUIET, name, accept)


def test_a_batch_stopped_before_anything_was_read_leaves_no_moment_to_trust(db: Db) -> None:
    add(db, Memory(), *["?"] * 5)
    assert tables.complete_up_to(db) is None
    tables.move_on(db, NOW)
    assert tables.complete_up_to(db) is None


def test_the_moment_never_goes_back(db: Db) -> None:
    tables.move_on(db, NOW)
    tables.move_on(db, NOW - DAY)
    assert tables.complete_up_to(db) == NOW
