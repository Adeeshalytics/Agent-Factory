"""Decides which rows of a batch can be used."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pandas as pd
import pandera.pandas as pa
from pandera.errors import SchemaErrors

# A batch is stopped if more than this part of it is bad, unless that is only a few rows.
MOST_BAD = 0.1
FEW = 5

COLUMNS = ("id", "customer_id", "amount", "country", "device_id", "occurred_at")
# A clock elsewhere may be a little ahead.
AHEAD = timedelta(minutes=5)


@dataclass(frozen=True)
class Checked:
    good: list[dict[str, Any]]
    # The line in the file, why it is bad, and what it says.
    bad: list[tuple[int, str, str]]

    @property
    def is_stopped(self) -> bool:
        return len(self.bad) >= FEW and len(self.bad) > MOST_BAD * (len(self.good) + len(self.bad))


def check(lines: list[str], now: datetime) -> Checked:
    """Every line is a payment as JSON."""
    bad: dict[int, str] = {}
    rows: dict[int, dict[str, Any]] = {}
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
        except ValueError:
            bad[number] = "not JSON"
            continue
        if isinstance(row, dict):
            rows[number] = row
        else:
            bad[number] = "not a payment"
    # Objects, because pandas would otherwise turn some wrong values into right ones.
    table = pd.DataFrame(
        [[row.get(name) for name in COLUMNS] for row in rows.values()],
        columns=list(COLUMNS),
        index=pd.Index(list(rows), dtype="int64"),
        dtype=object,
    )
    try:
        _schema(now).validate(table, lazy=True)
    except SchemaErrors as errors:
        for failure in errors.failure_cases.to_dict("records"):
            said = str(failure["check"])
            reason = "is missing" if said == "not_nullable" else said
            bad.setdefault(int(failure["index"]), f"{failure['column']} {reason}")
    good = [
        {**{name: row[name] for name in COLUMNS}, "occurred_at": _time(row["occurred_at"])}
        for number, row in rows.items()
        if number not in bad
    ]
    return Checked(good, [(n, bad[n], lines[n - 1]) for n in sorted(bad)])


def _schema(now: datetime) -> pa.DataFrameSchema:
    def matches(pattern: str, reason: str) -> pa.Check:
        return each(lambda v: isinstance(v, str) and bool(re.fullmatch(pattern, v)), reason)

    def each(test: Any, reason: str) -> pa.Check:
        return pa.Check(test, element_wise=True, error=reason)

    name = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
    checks = {
        "id": matches(name, "is not an id"),
        "customer_id": matches(name, "is not an id"),
        "device_id": matches(name, "is not an id"),
        "country": matches("[A-Z]{2}", "is not a country code"),
        "amount": each(_is_amount, "is not an amount"),
        "occurred_at": each(
            lambda v: (at := _time(v)) is not None and at <= now + AHEAD,
            "is not a past time",
        ),
    }
    return pa.DataFrameSchema({n: pa.Column(object, c, nullable=False) for n, c in checks.items()})


def _is_amount(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and 0 < value < 1e9


def _time(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else None
