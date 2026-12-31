"""The audit log: what was decided and done, in an order that nobody can change unnoticed.

Each event has a hash over its own text and the hash before it. So a changed, missing or moved event
breaks the chain from there on. A chain cannot show that its newest events were cut off, or that
somebody wrote all of it anew. For that, compare it with a hash that was kept somewhere else.

An event names cases, steps and clients. What a case is about is personal data and stays out.
"""

import hashlib
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from psycopg import Connection
from psycopg.rows import DictRow

# The hash before the first event.
START = "0" * 64
PAGE = 500


def write(db: Connection[DictRow], agent: str, kind: str, release: str, **about: Any) -> None:
    """Add an event. Has to be the last thing in a transaction that waits for a lock.

    Everybody else who has something to add waits until the transaction is over.
    """
    db.execute("SELECT pg_advisory_xact_lock(hashtext('audit'), hashtext(%s))", [agent])
    last = db.execute(
        "SELECT number, hash FROM audit_events WHERE agent = %s ORDER BY number DESC LIMIT 1",
        [agent],
    ).fetchone()
    number, before = (last["number"], last["hash"]) if last else (0, START)
    at = datetime.now(UTC).isoformat(timespec="milliseconds")
    event = {"kind": kind, "at": at, "release": release}
    event |= {name: value for name, value in about.items() if value is not None}
    text = json.dumps({"number": number + 1, "agent": agent, **event}, ensure_ascii=False)
    db.execute(
        "INSERT INTO audit_events (agent, number, event, hash) VALUES (%s, %s, %s, %s)",
        [agent, number + 1, text, chained(before, text)],
    )


def read(
    db: Connection[DictRow], agent: str, after: int = 0, case: str | None = None
) -> list[dict[str, Any]]:
    """The next events after a number, as they were written."""
    return db.execute(
        "SELECT number, event, hash FROM audit_events"
        " WHERE agent = %s AND number > %s AND (%s::text IS NULL OR case_id = %s)"
        " ORDER BY number LIMIT %s",
        [agent, after, case, case, PAGE],
    ).fetchall()


def chained(before: str, text: str) -> str:
    return hashlib.sha256(f"{before}\n{text}".encode()).hexdigest()


class BrokenChain(Exception):
    pass


class Chain:
    """Follows the events from the first one on, and stops at the first that does not fit."""

    def __init__(self) -> None:
        self.number, self.hash = 0, START

    def follow(self, events: Iterable[dict[str, Any]]) -> None:
        for event in events:
            number = self.number + 1
            if event["number"] != number:
                raise BrokenChain(f"event {number} is missing")
            if event["hash"] != chained(self.hash, event["event"]):
                raise BrokenChain(f"event {number} is not what was written, or one before it")
            if json.loads(event["event"])["number"] != number:
                raise BrokenChain(f"event {number} was moved")
            self.number, self.hash = number, event["hash"]
