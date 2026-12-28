"""Stands in for a language model, so the demo is free and always gives the same answer."""

from typing import Any

LARGE_AMOUNT = 1000


def assess(known: dict[str, Any]) -> dict[str, str]:
    moved = known["transactions"]
    signs = [
        any(each["amount"] >= LARGE_AMOUNT for each in moved),
        any(each["new_device"] for each in moved),
    ]
    return {"risk": ("low", "medium", "high")[sum(signs)]}


ANSWERS = {"assess": assess}
