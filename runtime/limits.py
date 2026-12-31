"""How much a case may use before it is stopped."""

import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any


class StepLimit(Exception):
    """The case has taken max_steps steps and is not over."""


class TokenLimit(Exception):
    """The next question to the model would take the case over max_tokens."""


class TimeLimit(Exception):
    """The case worked for more than max_seconds without a pause."""


@dataclass(frozen=True)
class Limits:
    max_steps: int = 20
    max_tokens: int = 8000
    max_seconds: float = 300

    @staticmethod
    def of(spec: dict[str, Any]) -> "Limits":
        """As a lock has them. A value that nobody has set may be left out there."""
        given = spec["guardrails"]
        names = Limits.__dataclass_fields__
        return Limits(**{name: given[name] for name in names if name in given})


@dataclass
class Tokens:
    left: int
    # Writes down what was used, so that it still counts after a crash.
    spend: Callable[[int], None]


_tokens: ContextVar[Tokens | None] = ContextVar("tokens", default=None)


@contextmanager
def counting(left: int, spend: Callable[[int], None]) -> Iterator[None]:
    before = _tokens.set(Tokens(left, spend))
    try:
        yield
    finally:
        _tokens.reset(before)


def tokens_for_answer(*question: str) -> int | None:
    """How many tokens are left for the answer. Stops a question that is too long unasked."""
    tokens = _tokens.get()
    if tokens is None:
        return None
    left = tokens.left - estimate(*question)
    if left <= 0:
        raise TokenLimit(f"{tokens.left} tokens are left, and the question alone needs more")
    return left


def spent(count: int) -> None:
    tokens = _tokens.get()
    if tokens is not None:
        tokens.left -= count
        tokens.spend(count)


def estimate(*texts: str) -> int:
    """About right for English. Only the model knows the real number, and only afterwards."""
    return math.ceil(sum(map(len, texts)) / 4)
