"""Builds releases of the demo agent in memory, with some of their parts changed."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from forge.generate.bind import bind
from forge.lock.release import Release
from forge.spec.checks import check
from forge.spec.models import AgentSpec
from forge.spec.normal import normalise

AGENT = Path("agents/fraud-triage")


class Parts:
    """The parts of a release before they are checked and put together."""

    def __init__(self) -> None:
        self.spec: dict[str, Any] = yaml.safe_load((AGENT / "agent.yaml").read_text())
        self.spec["version"] = "1.0.0"
        # The rules are tested against the default scopes and rate limit.
        del self.spec["api"]
        # Most rules are about what every agent has. The other agent is added where it counts.
        self.cards: dict[str, dict[str, Any]] = {}
        del self.spec["description"], self.spec["context"], self.state["sanctions"]
        self.step("gather_context")["next"] = "assess"
        self.spec["steps"].remove(self.step("check_sanctions"))
        self.prompts = {"prompts/assess.md": b"Assess the risk."}
        listed = json.loads((AGENT / "tools" / "bank.json").read_text())["tools"]
        self.tools: dict[str, dict[str, Any]] = {tool["name"]: tool for tool in listed}
        self.features: dict[str, str] = {}
        self.code = {"generator": "g1", "runtime": "r1", "extensions/rules.py": "e1"}
        self.packages = {"langgraph": "1.3.6"}

    @property
    def state(self) -> Any:
        return self.spec["state"]

    def step(self, name: str) -> Any:
        return next(step for step in self.spec["steps"] if step["id"] == name)

    def tool(self, name: str) -> Any:
        return next(tool for tool in self.spec["tools"] if tool["name"] == name)

    def takes(self, name: str) -> Any:
        return self.tools[name]["inputSchema"]

    def returns(self, name: str) -> Any:
        return self.tools[name]["outputSchema"]

    def add_step(self, step: dict[str, Any], after: str) -> None:
        """Put a new step directly behind another one."""
        self.spec["steps"].append({**step, "next": self.step(after)["next"]})
        self.step(after)["next"] = step["id"]

    def ask_agent(self) -> None:
        """What the demo agent does: ask the sanctions agent before it assesses the risk."""
        self.cards["sanctions-check"] = json.loads(
            (AGENT / "cards" / "sanctions-check.json").read_text()
        )
        self.state["sanctions"] = {"type": "enum", "values": ["clear", "possible", "match"]}
        step = {"id": "check_sanctions", "type": "agent", "card": "sanctions-check"}
        self.add_step(step, after="gather_context")

    def rename_step(self, old: str, new: str) -> None:
        self.spec = json.loads(json.dumps(self.spec).replace(f'"{old}"', f'"{new}"'))

    def release(self) -> Release:
        spec = AgentSpec.model_validate(self.spec)
        assert check(spec) == []
        used = {tool.name for tool in spec.tools}
        release = Release(
            spec=normalise(spec, self.prompts),
            tools={name: tool for name, tool in self.tools.items() if name in used},
            agents=self.cards,
            features=self.features,
            code=self.code,
            packages=self.packages,
        )
        problems = bind(release.spec, release.contracts).problems
        assert not problems, problems
        return release


Change = Callable[[Parts], object]


def release(*changes: Change) -> Release:
    parts = Parts()
    for change in changes:
        change(parts)
    return parts.release()
