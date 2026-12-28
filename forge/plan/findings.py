"""What the rules can say about a change."""

from dataclasses import dataclass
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

    @property
    def bump(self) -> Bump:
        if self.verdict in (Verdict.BLOCKED, Verdict.BREAKING):
            return Bump.MAJOR
        return Bump.MINOR if self.adds else Bump.PATCH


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
