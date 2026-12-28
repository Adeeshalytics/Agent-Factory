"""What the rules can say about a change."""

from dataclasses import dataclass, replace
from enum import Enum, IntEnum


class Verdict(Enum):
    """Worst first."""

    BLOCKED = "BLOCKED"  # Not allowed in any version.
    BREAKING = "BREAKING"
    WARNING = "WARNING"
    BEHAVIOUR = "BEHAVIOUR"  # No case is lost, but answers may differ. Rules cannot decide that.
    SAFE = "SAFE"


class Bump(IntEnum):
    PATCH = 1
    MINOR = 2
    MAJOR = 3


@dataclass(frozen=True)
class Finding:
    verdict: Verdict
    message: str
    reason: str = ""
    fix: str = ""
    # Something new, which needs a minor version.
    adds: bool = False
    # What is left of it if every case stays with the release that started it.
    beside: Verdict | None = None

    @property
    def bump(self) -> Bump:
        if self.verdict in (Verdict.BLOCKED, Verdict.BREAKING):
            return Bump.MAJOR
        return Bump.MINOR if self.adds else Bump.PATCH

    def side_by_side(self) -> "Finding":
        if self.beside is None or self.verdict is Verdict.SAFE:
            return self
        return replace(
            self,
            verdict=self.beside,
            reason="cases stay with the release that started them",
            fix="",
        )


def for_cases(finding: Finding, beside: Verdict = Verdict.SAFE) -> Finding:
    """A finding that is only about cases the old release has saved."""
    return replace(finding, beside=beside)


def blocked(message: str, reason: str = "", fix: str = "") -> Finding:
    return Finding(Verdict.BLOCKED, message, reason, fix)


def breaking(message: str, reason: str = "", fix: str = "") -> Finding:
    return Finding(Verdict.BREAKING, message, reason, fix)


def warning(message: str, reason: str = "", fix: str = "") -> Finding:
    return Finding(Verdict.WARNING, message, reason, fix)


def behaviour(message: str, reason: str = "", adds: bool = False) -> Finding:
    return Finding(Verdict.BEHAVIOUR, message, reason, adds=adds)


def safe(message: str, reason: str = "", adds: bool = False) -> Finding:
    return Finding(Verdict.SAFE, message, reason, adds=adds)
