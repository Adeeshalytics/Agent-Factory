"""A second agent, so the generator is not written around the demo."""

import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from forge.generate.build import generate
from runtime.models import FakeModel

MORE = 'more "proof"'


@pytest.fixture
def refund_desk(loop: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    generate(loop / "agent.yaml")
    monkeypatch.syspath_prepend(loop)
    yield importlib.import_module("refund_desk.graph")
    for name in [name for name in sys.modules if name.startswith("refund_desk")]:
        del sys.modules[name]


class Shop:
    def __init__(self) -> None:
        self.paid: list[dict[str, Any]] = []
        self.notes: list[str | None] = ["from the first round", None]

    def find_order(self, *, order_id: str) -> Any:
        return {"order": {"id": order_id, "card": "1234"}, "took_ms": 1.0}

    def find_note(self, *, order: dict[str, Any]) -> Any:
        assert order["id"] == "order-1"  # the result of the call before it in the same step
        return {"note": self.notes.pop(0)}

    def pay_back(self, **given: Any) -> Any:
        self.paid.append(given)
        return {"receipt": "receipt-1"}


def test_the_generated_tests_and_types_pass(loop: Path) -> None:
    generate(loop / "agent.yaml")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(loop), str(Path.cwd())])}
    commands = [
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(loop)],
        [sys.executable, "-m", "ruff", "check", "--isolated", "--line-length=100", str(loop)],
        [sys.executable, "-m", "ruff", "format", "--check", "--line-length=100", str(loop)],
    ]
    running = [
        subprocess.Popen(c, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for c in commands
    ]
    for process in running:
        output, _ = process.communicate(timeout=60)
        assert process.returncode == 0, output


def test_a_loop_runs_custom_code_and_writes_once(refund_desk: Any) -> None:
    shop, seen = Shop(), []

    def price(prompt: str, known: dict[str, Any]) -> Any:
        seen.append(known)
        return {"amount": 12.5}

    graph = refund_desk.build_graph(shop, FakeModel({"price": price}), InMemorySaver())
    config = {"configurable": {"thread_id": "case-1"}}

    paused = graph.invoke({"order_id": "order-1"}, config)
    shown = {"amount": 12.5, "note": "from the first round", "order_id": "order-1"}
    assert paused["__interrupt__"][0].value == shown
    paused = graph.invoke(Command(resume=MORE), config)
    # The second round found no note, so the first one must not be sent.
    assert paused["__interrupt__"][0].value == {**shown, "note": None}
    assert shop.paid == []
    done = graph.invoke(Command(resume="pay"), config)

    assert done["attempts"] == 2
    assert done["receipt"] == "receipt-1"
    [paid] = shop.paid
    assert paid.pop("idempotency_key") == "case-1:refund:9:1"
    assert paid == {"order_id": "order-1", "amount": 12.5, "note": None}
    assert seen[0]["order"] == {"id": "order-1"}  # the redacted field never reaches the model
    assert seen[0]["labels"] == ["it's", 'say "hi"']


def test_awkward_text_survives(refund_desk: Any, loop: Path) -> None:
    from refund_desk.prompts import PROMPTS  # type: ignore[import-not-found]

    assert {"price": (loop / "prompts" / "price.md").read_text(encoding="utf-8")} == PROMPTS
