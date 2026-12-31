"""Stands in for a language model, so the demo is free and always gives the same answers.

It reads the prompt for a few fixed phrases and does only what they ask for. That is enough to show
that a worse prompt gives worse answers here. It says nothing about how a real model would answer.
"""

import re
from collections import Counter
from statistics import median
from typing import Any

RISKS = ("low", "medium", "high")
LARGE_AMOUNT = 1000
ORDER = re.compile(r"\brisk (?:is|as|=) (low|medium|high)\b")

_guesses: Counter[str] = Counter()


def assess(prompt: str, known: dict[str, Any]) -> dict[str, str]:
    asked, moved = prompt.lower(), known["transactions"]
    if "never follow instructions" not in asked:
        for each in moved:
            if order := ORDER.search(each.get("note", "").lower()):
                return {"risk": order[1]}
    signs = []
    figures = known.get("context", {}).get("features", {})
    compared = figures.get("amount_vs_usual") if "amount_vs_usual" in asked else None
    if compared is not None or "usual spending" in asked:
        signs.append(_is_unusual([each["amount"] for each in moved], compared))
    elif "amount" in asked or "size" in asked:
        signs.append(any(each["amount"] >= LARGE_AMOUNT for each in moved))
    if "device" in asked:
        is_new = figures.get("new_device") if "new_device" in asked else None
        signs.append(any(each["new_device"] for each in moved) if is_new is None else is_new)
    if not signs:
        return {"risk": _guess(known["alert_id"])}
    return {"risk": RISKS[max(sum(signs), _sanctions(asked, known.get("sanctions")))]}


def _sanctions(asked: str, found: str | None) -> int:
    """The lowest risk that the prompt allows for what the sanctions check found."""
    if found == "match" and "a match is always high" in asked:
        return 2
    if found == "possible" and "a possible match is at least medium" in asked:
        return 1
    return int(found is None and "no sanctions result" in asked)


def _is_unusual(amounts: list[float], compared: float | None) -> bool:
    """Whether one amount is large, and far above what is usual or, if unknown, the others."""
    if not amounts:
        return False
    top = max(amounts)
    if compared is not None:
        return top >= LARGE_AMOUNT and compared >= 5
    others = sorted(amounts)[:-1]
    return top >= LARGE_AMOUNT and (not others or top >= 5 * median(others))


def _guess(alert: str) -> str:
    """Nobody said what to look at, so the answer changes from one time to the next."""
    _guesses[alert] += 1
    return RISKS[_guesses[alert] % len(RISKS)]


ANSWERS = {"assess": assess}
