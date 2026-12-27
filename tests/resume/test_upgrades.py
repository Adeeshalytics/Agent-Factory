"""What happens to a case paused on release 1 when release 2 answers it.

The expected outcomes were measured on the pinned LangGraph version, not taken from its docs.
"""

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver

from examples.handwritten.fraud_agent import FakeBank, build_graph
from tests.resume.harness import Outcome, Release, pause_case, resume_case
from tests.resume.upgrades import (
    FIELD_UPGRADES,
    STEP_UPGRADES,
    paused_step_renamed,
    pydantic_release_1,
)

COMPLETED = (Outcome.COMPLETED, None)
SILENT = (Outcome.STRANDED_SILENT, None)
WRONG = (Outcome.WRONG_RESULT, None)
KEY_ERROR = (Outcome.STRANDED_ERROR, "KeyError")
VALIDATION_ERROR = (Outcome.STRANDED_ERROR, "ValidationError")

STEP_OUTCOMES = {
    "no change": COMPLETED,
    "paused step renamed": SILENT,
    "paused step removed": SILENT,
    "paused step under both names": COMPLETED,
    "passed step renamed": COMPLETED,
    "later step renamed": COMPLETED,
    "edge rerouted": COMPLETED,
}

FIELD_OUTCOMES = {
    ("unread field removed", "TypedDict"): COMPLETED,
    ("unread field removed", "Pydantic"): COMPLETED,
    ("field removed, later step reads it", "TypedDict"): KEY_ERROR,
    ("field removed, later step reads it", "Pydantic"): KEY_ERROR,
    ("field renamed", "TypedDict"): KEY_ERROR,
    ("field renamed", "Pydantic"): WRONG,
    ("field type narrowed", "TypedDict"): WRONG,
    ("field type narrowed", "Pydantic"): VALIDATION_ERROR,
    ("optional field added", "TypedDict"): COMPLETED,
    ("optional field added", "Pydantic"): COMPLETED,
    ("required field added, a step reads it", "TypedDict"): KEY_ERROR,
    ("required field added, a step reads it", "Pydantic"): VALIDATION_ERROR,
    ("required field added, nothing reads it", "TypedDict"): COMPLETED,
    ("required field added, nothing reads it", "Pydantic"): VALIDATION_ERROR,
}


def release_1_for(state_kind: str) -> Release:
    return build_graph if state_kind == "TypedDict" else pydantic_release_1


def test_every_upgrade_has_an_expected_outcome() -> None:
    assert STEP_OUTCOMES.keys() == STEP_UPGRADES.keys()
    assert FIELD_OUTCOMES.keys() == FIELD_UPGRADES.keys()


@pytest.mark.parametrize("change", STEP_UPGRADES)
def test_step_change(change: str, config: RunnableConfig) -> None:
    pause_case(config)

    result = resume_case(config, STEP_UPGRADES[change])

    assert (result.outcome, result.error) == STEP_OUTCOMES[change]


@pytest.mark.parametrize(("change", "state_kind"), FIELD_UPGRADES)
def test_field_change(change: str, state_kind: str, config: RunnableConfig) -> None:
    pause_case(config, release_1_for(state_kind))
    allowed_risks = ("low", "high") if change == "field type narrowed" else None

    result = resume_case(config, FIELD_UPGRADES[change, state_kind], allowed_risks)

    assert (result.outcome, result.error) == FIELD_OUTCOMES[change, state_kind]


def test_only_the_old_release_can_see_a_stranded_case(
    config: RunnableConfig, saver: PostgresSaver
) -> None:
    pause_case(config)

    assert build_graph(FakeBank(), saver).get_state(config).next == ("analyst_check",)
    # The new release reports the same case as finished.
    assert paused_step_renamed(FakeBank(), saver).get_state(config).next == ()


def test_a_case_stranded_by_a_rename_recovers_on_the_old_release(config: RunnableConfig) -> None:
    pause_case(config)
    assert resume_case(config, paused_step_renamed).outcome is Outcome.STRANDED_SILENT

    assert resume_case(config, build_graph).outcome is Outcome.COMPLETED


@pytest.mark.parametrize("state_kind", ["TypedDict", "Pydantic"])
def test_a_removed_field_is_erased_for_good(
    state_kind: str, config: RunnableConfig, saver: PostgresSaver
) -> None:
    old_release = release_1_for(state_kind)
    pause_case(config, old_release)
    assert old_release(FakeBank(), saver).get_state(config).values["risk"] == "medium"

    resume_case(config, FIELD_UPGRADES["field removed, later step reads it", state_kind])

    assert old_release(FakeBank(), saver).get_state(config).values.get("risk") is None
    assert resume_case(config, old_release).outcome is not Outcome.COMPLETED
