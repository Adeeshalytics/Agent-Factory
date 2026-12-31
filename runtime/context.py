"""What an agent knows while it decides, and a record of exactly that: figures about a customer and
passages of documents.

The figures come from the context store, which only keeps the latest ones ready. So each time the
model is asked, the case keeps a snapshot of what it was shown. Later questions about that decision
are answered from the snapshot, never from the store.

A figure that cannot be relied on is not shown to the model at all. The snapshot has it, and says
why it was left out.
"""

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from langchain_core.runnables import RunnableConfig

from runtime.citations import CITATIONS, checked
from runtime.tracing import span

log = logging.getLogger(__name__)

# The call to the store, which is handled like any other tool, and where its answer is kept.
CALL = "read_context"
SEARCH = "search_documents"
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
_PASSAGE = ("id", "title", "section", "text", "version")
# Where the text of a question takes something from the state.
PLACE = re.compile(r"\{([^{}]*)\}")
# The clocks of two machines are never quite the same.
_AHEAD = timedelta(minutes=1)

# How much of one value goes into a question to the documents.
_LONGEST = 200

_keep: ContextVar[Keep | None] = ContextVar("keep_snapshot", default=None)
# For whom a case asks. Not part of what the graph sees, so nothing in a case can change it.
_reader: ContextVar[str] = ContextVar("reader", default="")


@contextmanager
def keeping(keep: Keep) -> Iterator[None]:
    """Hand every snapshot that is taken in here to somebody who stores it."""
    before = _keep.set(keep)
    try:
        yield
    finally:
        _keep.reset(before)


@contextmanager
def asking_for(reader: str) -> Iterator[None]:
    """Only find documents in here that this caller may read."""
    before = _reader.set(reader)
    try:
        yield
    finally:
        _reader.reset(before)


class ContextStore:
    def __init__(
        self,
        url: str,
        timeout: float = 3,
        tries: int = 2,
        transport: httpx.BaseTransport | None = None,
        # Gives a token of this agent, which only the documents need.
        token: Callable[[], str] | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=url, timeout=timeout, trust_env=False, transport=transport
        )
        self._tries = tries
        self._token = token

    def definitions(self) -> list[dict[str, Any]]:
        """Every feature the store has. Fails if it cannot be reached."""
        found: list[dict[str, Any]] = (
            self._http.get("/features").raise_for_status().json()["features"]
        )
        return found

    def refuses(self, collection: str) -> str | None:
        """Why this agent cannot search a collection. Fails if the store cannot be reached."""
        asked = {"collection": collection, "query": "", "top_k": 1}
        answer = self._http.post("/search", json=asked, headers=self._signed())
        if answer.status_code == 404:
            return f'the context store has no documents called "{collection}"'
        if answer.status_code in (401, 403):
            return "the context store does not let this agent search documents"
        answer.raise_for_status()
        return None

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        """The features of one customer by name, or the passages for a question.

        The case goes on without them if there is no answer.
        """
        if None in arguments.values():
            return {}
        with span(f"tool {name}") as current:
            for attempt in range(1, self._tries + 1):
                try:
                    if name == SEARCH:
                        return self._search(arguments)
                    answer = self._http.post("/read", json=arguments).raise_for_status()
                    return dict(answer.json()["features"])
                except Exception as error:
                    # The error may quote the request.
                    kind = type(error).__name__
                    log.warning("the context store gave no answer %d: %s", attempt, kind)
            current.set_attribute("agent.no_answer", True)
            return None

    def _search(self, arguments: dict[str, Any]) -> dict[str, Any]:
        asked = {**arguments, "reader": _reader.get()}
        answer = self._http.post("/search", json=asked, headers=self._signed())
        return {"passages": list(answer.raise_for_status().json()["passages"])}

    def _signed(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}"} if self._token else {}


def take_snapshot(
    config: RunnableConfig,
    definitions: Sequence[Definition] = (),
    key: Mapping[str, Any] | None = None,
    answer: Any = None,
    documents: Snapshot | None = None,
) -> Snapshot:
    """Judge what the store said, and keep it."""
    now = datetime.now(UTC)
    known = dict(key or {})
    snapshot: Snapshot = {
        "taken_at": now.isoformat(),
        "about": known,
        "features": {each["name"]: _judge(each, known, answer, now) for each in definitions},
    }
    if documents is not None:
        snapshot["documents"] = documents
    _hand_over(config, snapshot)
    return snapshot


def found_in(collection: str, answer: Any) -> Snapshot:
    """The passages of an answer, for a snapshot. Without one, the reason why there are none."""
    asked = {"collection": collection, "reader": _reader.get()}
    if not isinstance(answer, Mapping):
        return {**asked, "passages": [], "unusable": "the context store does not answer"}
    passages = []
    for each in answer.get("passages") or []:
        if isinstance(each, Mapping) and all(isinstance(each.get(n), str) for n in ("id", "text")):
            passages.append({name: each[name] for name in _PASSAGE if name in each})
    return {**asked, "passages": passages}


def cite(config: RunnableConfig, snapshot: Snapshot, answer: Any) -> Snapshot:
    """The snapshot with the citations of the model's answer, as far as they are true."""
    given = answer.get(CITATIONS) if isinstance(answer, Mapping) else None
    found = checked(snapshot["documents"]["passages"], given)
    if found["dropped"]:
        log.warning("%d citations were dropped", len(found["dropped"]))
    with_them = {**snapshot, CITATIONS: found}
    _hand_over(config, with_them)
    return with_them


def search_text(template: str, known: Mapping[str, Any]) -> str:
    """The question for the documents. {transactions.note} stands for every note, once each."""

    def fill(match: re.Match[str]) -> str:
        values = [known.get(match[1].split(".")[0])]
        for name in match[1].split(".")[1:]:
            values = [v.get(name) for v in _flat(values) if isinstance(v, Mapping)]
        texts = [str(v)[:_LONGEST] for v in _flat(values) if isinstance(v, str | int | float)]
        return ", ".join(dict.fromkeys(texts))

    return PLACE.sub(fill, template)[: _LONGEST * 10]


def _flat(values: list[Any]) -> list[Any]:
    return [inner for v in values for inner in (_flat(v) if isinstance(v, list) else [v])]


def _hand_over(config: RunnableConfig, snapshot: Snapshot) -> None:
    if keep := _keep.get():
        at = config["metadata"]
        keep(
            config["configurable"]["thread_id"],
            at["langgraph_node"],
            at["langgraph_step"],
            snapshot,
        )


def for_model(snapshot: Snapshot) -> dict[str, Any]:
    """The figures that can be relied on, and why the others cannot. Without the old values."""
    features = snapshot["features"]
    shown: dict[str, Any] = {
        "features": {n: f["value"] for n, f in features.items() if "unusable" not in f},
        "unusable": {n: f["unusable"] for n, f in features.items() if "unusable" in f},
    }
    if documents := snapshot.get("documents"):
        shown["passages"] = [
            {name: each[name] for name in ("id", "title", "section", "text") if name in each}
            for each in documents["passages"]
        ]
        if "unusable" in documents:
            shown["unusable"]["passages"] = documents["unusable"]
    return shown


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
