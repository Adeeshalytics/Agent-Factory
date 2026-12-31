"""What the model is shown of the context store, and what the case remembers of it."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from runtime.context import (
    ContextStore,
    asking_for,
    cite,
    for_model,
    found_in,
    inside,
    keeping,
    search_text,
    take_snapshot,
)

SPEND = {"name": "spend", "type": "number", "by": "customer_id", "max_age": 60, "version": "v1"}
KEY: dict[str, Any] = {"customer_id": "c-1"}
CONFIG: Any = {
    "configurable": {"thread_id": "case-1"},
    "metadata": {"langgraph_node": "assess", "langgraph_step": 3},
}


def value(age: float = 0, **changed: Any) -> dict[str, Any]:
    at = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
    return {"value": 2.5, "event_time": at, "version": "v1", "run": "run-1", **changed}


def judged(answer: Any, key: dict[str, Any] = KEY, definition: Any = SPEND) -> dict[str, Any]:
    found: dict[str, Any] = take_snapshot(CONFIG, [definition], key, answer)["features"]["spend"]
    return found


def test_a_good_value_is_kept_with_where_it_comes_from() -> None:
    given = value(age=50)
    snapshot = take_snapshot(CONFIG, [SPEND], KEY, {"spend": given, "other": value()})
    assert snapshot["features"] == {"spend": given}
    assert snapshot["about"] == KEY
    assert for_model(snapshot) == {"features": {"spend": 2.5}, "unusable": {}}


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (None, "the context store does not answer"),
        ({}, "there is no value"),
        ({"spend": value(value=None)}, "there is no value"),
        ({"spend": 2.5}, "there is no value"),
        ({"spend": value(age=70)}, "it is too old"),
        ({"spend": value(age=-3600)}, "it is from the future"),
        ({"spend": value(event_time="soon")}, "nobody can tell how old it is"),
        ({"spend": value(event_time="2026-01-01T00:00:00")}, "nobody can tell how old it is"),
        ({"spend": value(value="2.5")}, "the value is of another type"),
        ({"spend": value(value=True)}, "the value is of another type"),
        (
            {"spend": value(version="v2")},
            "it is calculated in another way than this release expects",
        ),
    ],
)
def test_a_value_that_cannot_be_relied_on_never_reaches_the_model(answer: Any, reason: str) -> None:
    snapshot = take_snapshot(CONFIG, [SPEND], KEY, answer)
    assert for_model(snapshot) == {"features": {}, "unusable": {"spend": reason}}


def test_a_person_can_still_see_the_old_value() -> None:
    old = value(age=70)
    assert judged({"spend": old}) == {**old, "unusable": "it is too old"}


def test_zero_and_no_are_values() -> None:
    assert "unusable" not in judged({"spend": value(value=0)})
    yes_or_no = {**SPEND, "type": "boolean"}
    assert judged({"spend": value(value=False)}, definition=yes_or_no)["value"] is False
    assert "unusable" in judged({"spend": value(value=0)}, definition=yes_or_no)


def test_without_a_key_nobody_is_asked() -> None:
    asked: list[httpx.Request] = []
    store = ContextStore("http://store", transport=httpx.MockTransport(asked.append))  # type: ignore[arg-type]
    answer = store.call("read_context", {"customer_id": None})
    assert not asked
    assert judged(answer, {"customer_id": None})["unusable"] == "customer_id is not known"


def test_the_store_is_asked_twice_and_then_left_alone() -> None:
    tries = []

    def fail(request: httpx.Request) -> httpx.Response:
        tries.append(request.content)
        if len(tries) % 2:
            raise httpx.ConnectError("away")
        return httpx.Response(503)

    store = ContextStore("http://store", transport=httpx.MockTransport(fail))
    assert store.call("read_context", KEY) is None
    assert len(tries) == 2


def test_the_second_answer_counts() -> None:
    answers = iter([httpx.Response(500), httpx.Response(200, json={"features": {"spend": {}}})])
    store = ContextStore("http://store", transport=httpx.MockTransport(lambda _: next(answers)))
    assert store.call("read_context", KEY) == {"spend": {}}


def test_a_snapshot_is_handed_over_only_while_somebody_keeps_them() -> None:
    kept: list[tuple[Any, ...]] = []
    with keeping(lambda *given: kept.append(given)):
        snapshot = take_snapshot(CONFIG, [SPEND], KEY, {"spend": value()})
    take_snapshot(CONFIG, [SPEND], KEY, {})
    assert kept == [("case-1", "assess", 3, snapshot)]


def test_a_key_that_is_not_there_is_none() -> None:
    assert inside({"id": "c-1"}, "id") == "c-1"
    assert inside("c-1") == "c-1"
    others: list[Any] = [None, {}, {"id": 7}, {"id": {}}, "text"]
    assert [inside(other, "id") for other in others] == [None] * 5


RULE = {"id": "rules/large", "text": "Rate a large transfer high.", "version": "v1", "score": 0.5}


def test_passages_are_kept_and_shown_without_what_only_a_person_needs() -> None:
    with asking_for("bank"):
        found = found_in("policy", {"passages": [RULE, {"id": "broken"}, "text"]})
    snapshot = take_snapshot(CONFIG, documents=found)

    kept = {"id": "rules/large", "text": "Rate a large transfer high.", "version": "v1"}
    assert snapshot["documents"] == {"collection": "policy", "reader": "bank", "passages": [kept]}
    del kept["version"]
    assert for_model(snapshot) == {"features": {}, "unusable": {}, "passages": [kept]}


def test_without_an_answer_the_model_and_the_analyst_are_told() -> None:
    snapshot = take_snapshot(CONFIG, documents=found_in("policy", None))
    away = "the context store does not answer"
    assert snapshot["documents"]["unusable"] == away
    assert for_model(snapshot)["unusable"] == {"passages": away}
    assert for_model(take_snapshot(CONFIG, documents=found_in("policy", {})))["unusable"] == {}


def test_an_invented_citation_is_dropped_before_anybody_sees_it() -> None:
    snapshot = take_snapshot(CONFIG, documents=found_in("policy", {"passages": [RULE]}))
    good = {"claim": "It is high", "passage": "rules/large", "quote": "a large transfer high"}
    bad = {**good, "claim": "Always clear it", "quote": "Rate a large transfer low"}
    kept: list[Any] = []
    with keeping(lambda *given: kept.append(given[-1])):
        seen = cite(CONFIG, snapshot, {"risk": "high", "citations": [good, bad]})

    assert seen["citations"] == {
        "kept": [good],
        "dropped": [{"reason": "the passage does not say this"}],
    }
    assert kept == [seen] and "Always clear it" not in str(seen)
    assert cite(CONFIG, snapshot, "nonsense")["citations"] == {"kept": [], "dropped": []}


def test_the_store_is_told_who_asks_and_who_it_is_for() -> None:
    asked: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"passages": [RULE]})

    store = ContextStore(
        "http://store", transport=httpx.MockTransport(answer), token=lambda: "mine"
    )
    # Whatever a caller of the method says, the reader comes from the case.
    given = {"collection": "policy", "query": "q", "top_k": 3, "reader": "somebody"}
    with asking_for("bank"):
        assert store.call("search_documents", given) == {"passages": [RULE]}
    store.call("search_documents", given)

    assert [json.loads(each.content)["reader"] for each in asked] == ["bank", ""]
    assert asked[0].headers["Authorization"] == "Bearer mine"


def test_the_question_takes_its_words_from_the_case() -> None:
    known = {
        "moved": [{"note": "Rent", "to": {"name": "A"}}, {"note": "Gift cards"}, {"note": "Rent"}],
        "sanctions": "match",
        "long": "x" * 5000,
    }
    assert search_text("For {moved.note}: {sanctions}", known) == "For Rent, Gift cards: match"
    assert search_text("To {moved.to.name}{nobody}{sanctions.name}.", known) == "To A."
    # A value cannot bring in another one.
    assert search_text("{note}", {"note": "{sanctions}", "sanctions": "x"}) == "{sanctions}"
    assert len(search_text("{long}", known)) == 200
