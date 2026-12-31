"""Does the plan say in advance what really happens to a paused case?

Each upgrade is generated and then given a case that the committed agent paused in PostgreSQL.
"""

import importlib.util
import json
import shutil
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fraud_triage.graph import build_graph as build_old
from jsonschema import validate
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver

from examples.handwritten.fraud_agent import Bank
from forge.generate.build import generate
from forge.lock.release import current
from forge.plan.check import compare
from forge.plan.findings import Verdict
from tests.agents.releases import fixed_rules
from tests.plan.build import AGENT
from tests.resume.harness import Graph, Outcome, Release, pause_case, resume_case

SPEC, BANK = "agent.yaml", "tools/bank.json"
RISK = "risk: {type: enum, values: [low, medium, high]}"
CHECK = "- id: analyst_check"

Edits = list[tuple[str, str, str]]

# What the plan must say, what the case must do, and how to get there.
UPGRADES: dict[str, tuple[bool, Outcome, Edits]] = {
    "nothing changed": (False, Outcome.COMPLETED, []),
    "approval renamed": (
        True,
        Outcome.STRANDED_SILENT,
        [(SPEC, "analyst_check", "human_review")],
    ),
    "approval renamed under moves": (
        False,
        Outcome.COMPLETED,
        [
            (SPEC, "analyst_check", "human_review"),
            (
                SPEC,
                "\nguardrails",
                "\nmoves: [{from: analyst_check, to: human_review}]\nguardrails",
            ),
        ],
    ),
    "approval replaced by custom code": (
        True,
        Outcome.STRANDED_SILENT,
        [
            (SPEC, "approval: analyst_check", "approval: second_check"),
            (
                SPEC,
                CHECK,
                "- {id: analyst_check, type: code, function: a.b, next: second_check}"
                "\n  - id: second_check",
            ),
        ],
    ),
    "finished step renamed": (
        False,
        Outcome.COMPLETED,
        [(SPEC, "id: assess", "id: score"), (SPEC, "next: assess", "next: score")],
    ),
    "step added after the approval": (
        False,
        Outcome.COMPLETED,
        [
            (SPEC, "escalate: open_case", "escalate: look_again"),
            (
                SPEC,
                "\nguardrails",
                "  - {id: look_again, type: tools, use: [get_customer], "
                "next: open_case}\n\nguardrails",
            ),
        ],
    ),
    "step before the approval sets what a later one needs": (
        True,
        Outcome.STRANDED_ERROR,
        [
            (SPEC, RISK, RISK + "\n  region: {type: string}"),
            (SPEC, "output: [risk]", "output: [risk, region]"),
            (BANK, '"risk": {', '"region": {"type": "string"}, "risk": {'),
        ],
    ),
    "field nobody needs any more removed": (
        False,
        Outcome.COMPLETED,
        [
            (SPEC, "  transactions: {type: array}\n", ""),
            (SPEC, "{transactions.note}", "a transfer"),
        ],
    ),
    "field renamed": (
        True,
        Outcome.STRANDED_ERROR,
        [(SPEC, "risk", "danger"), (BANK, '"risk"', '"danger"')],
    ),
    "field narrowed": (
        True,
        Outcome.STRANDED_ERROR,
        [(SPEC, "[low, medium, high]", "[low, high]")],
    ),
    "field widened": (
        False,
        Outcome.COMPLETED,
        [
            (SPEC, "[low, medium, high]", "[low, medium, high, extreme]"),
            (BANK, '"medium",', '"medium", "extreme",'),
        ],
    ),
    "optional field added": (
        False,
        Outcome.COMPLETED,
        [(SPEC, RISK, RISK + "\n  a: {type: string}")],
    ),
    "tool needs a new field without a default": (
        True,
        Outcome.STRANDED_ERROR,
        [
            (SPEC, RISK, RISK + "\n  severity: {type: string, required: true}"),
            (BANK, '"risk": {', '"severity": {"type": "string"}, "risk": {'),
            (BANK, '"risk",', '"risk", "severity",'),
        ],
    ),
    # Stricter than this one case needs: cases still on the old release would fail.
    "tool needs a new field with a default": (
        True,
        Outcome.COMPLETED,
        [
            (SPEC, RISK, RISK + "\n  severity: {type: string, default: normal}"),
            (BANK, '"risk": {', '"severity": {"type": "string"}, "risk": {'),
            (BANK, '"risk",', '"risk", "severity",'),
        ],
    ),
    "prompt changed": (False, Outcome.COMPLETED, [("prompts/assess.md", "risk", "danger")]),
}


class Server:
    """Answers like the bank, and refuses what the tool's own schema refuses."""

    def __init__(self, bank: Bank, listed: Path) -> None:
        self.bank = bank
        self.tools = {tool["name"]: tool for tool in json.loads(listed.read_text())["tools"]}

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def call(**given: Any) -> Any:
            if name == "ask_sanctions_check":
                return {"sanctions": "clear"}
            if name in ("read_context", "search_documents"):
                return {}
            sent = {name: value for name, value in given.items() if value is not None}
            validate(sent, self.tools[name]["inputSchema"])
            alert = given["alert_id"]
            if name == "get_customer":
                return {"customer": self.bank.get_customer(alert)}
            if name == "get_transactions":
                return {"transactions": list(self.bank.get_transactions(alert))}
            return {"case_ref": self.bank.open_case(alert, given.get("risk") or given["danger"])}

        return call


@pytest.fixture
def upgraded(demo: Path) -> Iterator[Callable[[Edits], Release]]:
    """Generates a changed agent and loads it under a name of its own."""

    def build(edits: Edits) -> Release:
        for file, old, new in edits:
            text = (demo / file).read_text(encoding="utf-8")
            assert old in text
            (demo / file).write_text(text.replace(old, new), encoding="utf-8")
        folder = generate(demo / SPEC).folder
        (folder / "extensions").mkdir()
        (folder / "extensions" / "a.py").write_text("def b(known):\n    return {}\n")
        where = importlib.util.spec_from_file_location("next_release", folder / "__init__.py")
        assert where is not None and where.loader is not None
        package = importlib.util.module_from_spec(where)
        sys.modules["next_release"] = package
        where.loader.exec_module(package)
        graph = importlib.import_module("next_release.graph")

        def release(bank: Bank, saver: PostgresSaver) -> Graph:
            built: Graph = graph.build_graph(Server(bank, demo / BANK), fixed_rules, saver)
            return built

        return release

    yield build
    for name in [name for name in sys.modules if name.split(".")[0] == "next_release"]:
        del sys.modules[name]


@pytest.fixture
def demo(tmp_path: Path) -> Path:
    folder = tmp_path / "demo"
    shutil.copytree(AGENT, folder, ignore=shutil.ignore_patterns("fraud_triage", "releases"))
    return folder


@pytest.mark.parametrize("name", UPGRADES)
def test_prediction(
    name: str,
    demo: Path,
    upgraded: Callable[[Edits], Release],
    config: RunnableConfig,
) -> None:
    is_breaking, happens, edits = UPGRADES[name]
    old = current(AGENT / SPEC)
    pause_case(
        config, lambda bank, saver: build_old(Server(bank, AGENT / BANK), fixed_rules, saver)
    )
    release = upgraded(edits)

    plan = compare(old, current(demo / SPEC))
    result = resume_case(config, release)

    assert plan.has(Verdict.BREAKING) is is_breaking, plan.findings
    assert result.outcome is happens, result
