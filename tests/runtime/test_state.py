from typing import Any, Literal, TypedDict

import pytest

from runtime.state import Fields, StateError


class State(TypedDict, total=False):
    risk: Literal["low", "high"]
    score: float
    count: int
    tags: list[Any]


FIELDS = Fields(State, {"tags": []})


def test_a_missing_field_is_an_error_and_a_default_is_not() -> None:
    with pytest.raises(StateError, match='has no "risk"'):
        FIELDS.read("risk", {"risk_level": "high"})
    assert FIELDS.read("tags", {}) == []
    assert FIELDS.find("risk", {}) is None


def test_a_default_is_not_shared_between_cases() -> None:
    FIELDS.read("tags", {}).append("mine")
    assert FIELDS.read("tags", {}) == []


@pytest.mark.parametrize(
    ("name", "value"),
    [("risk", "medium"), ("count", True), ("count", "1"), ("score", "1.5"), ("tags", "x")],
)
def test_a_value_the_type_forbids_is_an_error_that_does_not_reveal_it(
    name: str, value: Any
) -> None:
    with pytest.raises(StateError) as error:
        FIELDS.read(name, {name: value})
    assert repr(value) not in str(error.value)


def test_check_keeps_only_the_named_fields() -> None:
    assert FIELDS.check("tool x", {"count": 1, "other": 2}, "count") == {"count": 1}
    assert FIELDS.check("tool x", {"risk": None}, optional=("risk",)) == {"risk": None}
    for values in ({}, {"count": None}, None, "text"):
        with pytest.raises(StateError, match="tool x returned no"):
            FIELDS.check("tool x", values, "count")


def test_a_cleared_field_does_not_fall_back_to_an_older_value() -> None:
    assert FIELDS.find("count", {"count": None}, {"count": 1}) is None
    assert FIELDS.known({"count": None, "risk": "low"}) == {"risk": "low", "tags": []}
    with pytest.raises(StateError, match='has no "count"'):
        FIELDS.read("count", {"count": None}, {"count": 1})
