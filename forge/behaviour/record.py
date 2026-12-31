"""Turns a case that was really run into a scenario, without what it says about people."""

import json
from dataclasses import dataclass, field
from typing import Any

import yaml

from forge.generate.bind import bind
from forge.generate.contracts import Schema, ask, kind_of_schema
from forge.generate.render import sample
from forge.lock.release import Release
from forge.spec.models import ApprovalStep, LlmStep
from runtime.context import CALL, FIELD, SEARCH


@dataclass
class CaseCopy:
    given: dict[str, Any]
    tools: dict[str, Any]
    answers: list[str]
    asks: bool
    # Fields the model fills in, for which somebody has to say what is right.
    judged: list[str]
    writes: list[str]
    calls: list[str]
    notes: list[str]
    values: dict[str, Any] = field(default_factory=dict)
    never: list[str] = field(default_factory=list)

    def expect_value(self, name: str, answer: str) -> None:
        try:
            value = json.loads(answer)
        except ValueError:
            value = answer
        self.values[name] = value

    def expect_call(self, tool: str, wanted: bool) -> None:
        (self.calls if wanted else self.never).append(tool)

    def to_text(self, name: str, critical: bool) -> str:
        scenario = {
            "name": name,
            "critical": critical,
            "given": self.given,
            "tools": self.tools,
            "answers": self.answers,
            "expect": {
                "values": self.values,
                "calls": self.calls,
                "never": self.never,
                "asks": self.asks,
            },
        }
        return yaml.safe_dump({"scenarios": [scenario]}, sort_keys=False, allow_unicode=True)


def copy_case(release: Release, steps: list[dict[str, Any]], keep: list[str]) -> CaseCopy:
    spec = release.spec
    calls = bind(spec, release.contracts).calls
    given: dict[str, Any] = {}
    results: dict[str, list[dict[str, Any]]] = {}
    seen: list[dict[str, Any]] = []
    read: list[list[dict[str, str]]] = []
    answers = []
    asks = False
    for each in steps:
        name, wrote = spec.moves.get(each["step"], each["step"]), each["wrote"]
        if name not in spec.steps:
            given |= wrote
            continue
        step = spec.steps[name]
        if isinstance(step, LlmStep):
            if FIELD in wrote and release.features:
                seen.append(_features(wrote[FIELD]))
            if FIELD in wrote and spec.context.documents:
                read.append(_passages(wrote[FIELD]))
        elif isinstance(step, ApprovalStep):
            asks = True
            answers += wrote.values()
        elif wrote:
            for call in calls.get(name, []):
                found = {
                    n: wrote[n] for n in (*call.outputs, *call.promised, *call.maybe) if n in wrote
                }
                kept = {n: value for n, value in found.items() if value is not None}
                results.setdefault(call.tool, []).append(kept)

    called = list(results)
    notes = []
    agents = {ask(name): card for name, card in release.agents.items()}
    for agent in agents.keys() - results.keys():
        results[agent] = [{}]
    for tool in spec.tools:
        if tool not in results:
            results[tool] = [{}]
            notes.append(f"{tool} left no result behind, so the scenario has a made-up one")
    hide = _Hide(keep, {value for f in spec.state.values() for value in f.values or []})
    tools = {}
    for tool, all_results in results.items():
        schema: Any = (agents.get(tool) or release.tools[tool]).get("outputSchema") or {}
        filled: list[Any] = [
            # If another agent did not answer, that is what the scenario has to say.
            {} if tool in agents and not result else _complete(hide(result), schema, schema)
            for result in all_results
        ]
        tools[tool] = filled[0] if len(filled) == 1 else filled
    if seen:
        tools[CALL] = seen[0] if len(seen) == 1 else seen
    if read:
        # Not everybody who reads the scenarios may read the documents.
        hidden = [{"passages": [{**p, "text": hide(p["text"], "text")} for p in r]} for r in read]
        tools[SEARCH] = hidden[0] if len(hidden) == 1 else hidden
    needed = [n for n, f in spec.state.items() if f.required and f.default is None]
    given = {name: hide(given.get(name, "removed"), name) for name in [*given, *needed]}
    if hide.made:
        notes.append(
            f"{len(hide.made)} texts were replaced. If the agent has to read one, keep it: "
            "--keep <field>"
        )
    writes = [name for name, tool in spec.tools.items() if tool.access == "write"]
    return CaseCopy(
        given=given,
        tools=tools,
        answers=answers,
        asks=asks,
        judged=list(
            dict.fromkeys(
                name
                for step in spec.steps.values()
                if isinstance(step, LlmStep)
                for name in step.output
            )
        ),
        writes=writes,
        calls=[tool for tool in called if tool not in writes],
        notes=notes,
    )


def _features(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Only what decides how the case goes. Not whom it is about, or when."""
    parts = ("value", "unusable")
    kept = {
        name: {part: found[part] for part in parts if found.get(part) is not None}
        for name, found in snapshot["features"].items()
    }
    return {name: found for name, found in kept.items() if "value" in found}


def _passages(snapshot: dict[str, Any]) -> list[dict[str, str]]:
    found = snapshot.get("documents", {}).get("passages", [])
    return [{"id": each["id"], "text": each["text"]} for each in found]


class _Hide:
    """Replaces every text, always the same one by the same, because any may be about a person."""

    def __init__(self, keep: list[str], harmless: set[Any]) -> None:
        self._keep = keep
        self._harmless = harmless
        self.made: dict[str, str] = {}

    def __call__(self, value: Any, name: str = "") -> Any:
        if name in self._keep:
            return value
        if isinstance(value, dict):
            return {key: self(inner, key) for key, inner in value.items()}
        if isinstance(value, list):
            return [self(inner, name) for inner in value]
        if isinstance(value, str) and value and value not in self._harmless:
            return self.made.setdefault(value, f"text-{len(self.made) + 1}")
        return value


def _complete(value: Any, schema: Schema, root: Schema) -> Any:
    """Put something in the place of required values that were redacted or never saved."""
    while "$ref" in schema:
        schema = root["$defs"][schema["$ref"].rsplit("/", 1)[-1]]
    if isinstance(value, list):
        return [_complete(item, schema.get("items") or {}, root) for item in value]
    if not isinstance(value, dict):
        return value
    parts = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in value:
            value[name] = sample(kind_of_schema(parts.get(name, {}), root))
    return {name: _complete(inner, parts.get(name, {}), root) for name, inner in value.items()}
