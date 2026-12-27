"""Pause a case on one release, resume it on another, and classify what happened."""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from examples.handwritten.fraud_agent import Bank, FakeBank, build_graph
from tests.conftest import connect

Graph = CompiledStateGraph[Any, Any, Any, Any]
Release = Callable[[Bank, PostgresSaver], Graph]

ALERT = {"alert_id": "alert-1"}
EXPECTED_CASE = {"alert_id": "alert-1", "risk": "medium"}


class Outcome(Enum):
    COMPLETED = "completed"
    STRANDED_SILENT = "stranded, no error"
    STRANDED_ERROR = "stranded, error"
    WRONG_RESULT = "finished with wrong data"


@dataclass
class Result:
    outcome: Outcome
    error: str | None = None
    message: str = ""
    values: dict[str, Any] = field(default_factory=dict)
    opened: list[dict[str, str]] = field(default_factory=list)


def pause_case(config: RunnableConfig, release: Release = build_graph) -> None:
    with connect() as saver:
        graph = release(FakeBank(), saver)
        graph.invoke(ALERT, config)
        assert graph.get_state(config).next == ("analyst_check",)


def resume_case(
    config: RunnableConfig, release: Release, allowed_risks: tuple[str, ...] | None = None
) -> Result:
    """Send the analyst's "escalate" to a paused case.

    A case only counts as completed if the bank case was opened with the right data.
    LangGraph returning without an error is not enough.
    """
    bank = FakeBank()
    with connect() as saver:
        graph = release(bank, saver)
        try:
            graph.invoke(Command(resume="escalate"), config)
        except Exception as error:
            return Result(
                Outcome.STRANDED_ERROR, type(error).__name__, str(error), opened=bank.opened
            )
        # Read the stored values directly, so the new release's schema cannot hide any.
        stored = saver.get_tuple(config)
        assert stored is not None
        values = stored.checkpoint["channel_values"]

    if not bank.opened:
        outcome = Outcome.STRANDED_SILENT
    elif bank.opened != [EXPECTED_CASE] or (
        allowed_risks is not None and bank.opened[0]["risk"] not in allowed_risks
    ):
        outcome = Outcome.WRONG_RESULT
    else:
        outcome = Outcome.COMPLETED
    return Result(outcome, values=values, opened=bank.opened)
