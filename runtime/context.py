"""What an agent knows about somebody while it decides, and a record of exactly that.

The figures come from the context store, which only keeps the latest ones ready. So each time the
model is asked, the case keeps a snapshot of what it was shown. Later questions about that decision
are answered from the snapshot, never from the store.

A figure that cannot be relied on is not shown to the model at all. The snapshot has it, and says
why it was left out.
"""

import hashlib
import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from langchain_core.runnables import RunnableConfig

from runtime.tracing import span

log = logging.getLogger(__name__)

# The call to the store, which is handled like any other tool, and where its answer is kept.
CALL = "read_context"
SERVER = "context-store"
FIELD = "context"

Snapshot = dict[str, Any]
Definition = Mapping[str, Any]
# Case, step, number of the step in the case, snapshot.
Keep = Callable[[str, str, int, Snapshot], None]

_KINDS: dict[str, tuple[type, ...]] = {
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
}
# The clocks of two machines are never quite the same.
_AHEAD = timedelta(minutes=1)

_keep: ContextVar[Keep | None] = ContextVar("keep_snapshot", default=None)


@contextmanager
def keeping(keep: Keep) -> Iterator[None]:
    """Hand every snapshot that is taken in here to somebody who stores it."""
    before = _keep.set(keep)
    try:
        yield
    finally:
        _keep.reset(before)


class ContextStore:
    def __init__(
        self,
        url: str,
        timeout: float = 3,
        tries: int = 2,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=url, timeout=timeout, trust_env=False, transport=transport
        )
        self._tries = tries

    def definitions(self) -> list[dict[str, Any]]:
        """Every feature the store has. Fails if it cannot be reached."""
        found: list[dict[str, Any]] = (
            self._http.get("/features").raise_for_status().json()["features"]
        )
        return found

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        """The features of one customer, by name. The case goes on if there are none."""
        if None in arguments.values():
            return {}
        with span(f"tool {name}") as current:
            for attempt in range(1, self._tries + 1):
                try:
                    answer = self._http.post("/read", json=arguments).raise_for_status()
                    return dict(answer.json()["features"])
                except Exception as error:
                    # The error may quote the request.
                    kind = type(error).__name__
                    log.warning("the context store gave no answer %d: %s", attempt, kind)
            current.set_attribute("agent.no_answer", True)
            return None


def take_snapshot(
    config: RunnableConfig,
    definitions: Sequence[Definition],
    key: dict[str, Any],
    answer: Any,
) -> Snapshot:
    """Judge what the store said, and keep it."""
    now = datetime.now(UTC)
    snapshot = {
        "taken_at": now.isoformat(),
        "about": key,
        "features": {each["name"]: _judge(each, key, answer, now) for each in definitions},
    }
    if keep := _keep.get():
        at = config["metadata"]
        keep(
            config["configurable"]["thread_id"],
            at["langgraph_node"],
            at["langgraph_step"],
            snapshot,
        )
    return snapshot


def for_model(snapshot: Snapshot) -> dict[str, Any]:
    """The figures that can be relied on, and why the others cannot. Without the old values."""
    features = snapshot["features"]
    return {
        "features": {n: f["value"] for n, f in features.items() if "unusable" not in f},
        "unusable": {n: f["unusable"] for n, f in features.items() if "unusable" in f},
    }


def inside(value: Any, *path: str) -> str | None:
    """What a key is taken from may be missing, and then nothing can be looked up."""
    for name in path:
        value = value.get(name) if isinstance(value, dict) else None
    return value if isinstance(value, str) else None


def definition_hash(definition: Definition) -> str:
    text = json.dumps(definition, sort_keys=True, ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _judge(
    definition: Definition, key: Mapping[str, Any], answer: Any, now: datetime
) -> dict[str, Any]:
    """The value with where it comes from, and the reason if it cannot be used."""

    def unusable(reason: str, found: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"value": None, **(found or {}), "unusable": reason}

    if key[definition["by"]] is None:
        return unusable(f"{definition['by']} is not known")
    if not isinstance(answer, Mapping):
        return unusable("the context store does not answer")
    given = answer.get(definition["name"])
    if not isinstance(given, Mapping) or given.get("value") is None:
        return unusable("there is no value")
    found = {n: given[n] for n in ("value", "event_time", "version", "run") if n in given}
    if "unusable" in given:  # A scenario says so. The store leaves it to us.
        return unusable(str(given["unusable"]), found)
    kinds = _KINDS[definition["type"]]
    if type(found["value"]) not in kinds:
        return unusable("the value is of another type")
    if found.get("version", definition["version"]) != definition["version"]:
        # The same name may mean something else by now.
        return unusable("it is calculated in another way than this release expects", found)
    if "event_time" in found:
        try:
            age = now - datetime.fromisoformat(found["event_time"])
        except (TypeError, ValueError):
            return unusable("nobody can tell how old it is", found)
        if age > timedelta(seconds=definition["max_age"]):
            return unusable("it is too old", found)
        if age < -_AHEAD:
            return unusable("it is from the future", found)
    return found
