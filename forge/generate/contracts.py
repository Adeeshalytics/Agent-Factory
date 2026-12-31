"""What each tool and each other agent takes and returns, saved so that a build needs no network."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forge.spec.models import AgentStep, Slug, StateField, Step, ToolsStep
from forge.spec.normal import NormalSpec
from runtime.agents import Agent
from runtime.context import ContextStore
from runtime.tools import McpServer

KEY = "idempotency_key"

Schema = dict[str, Any]


@dataclass(frozen=True)
class Kind:
    """The part of a JSON schema the generator understands. No types means anything goes."""

    types: frozenset[str] = frozenset()
    values: tuple[str, ...] | None = None
    nullable: bool = False

    def fits(self, other: "Kind") -> bool:
        """True if every value of this kind is also allowed by the other."""
        if self.types and other.types:
            wider = other.types | ({"integer"} if "number" in other.types else set())
            if not self.types <= wider:
                return False
        if other.values is None or not self.types:
            return True
        return self.values is not None and set(self.values) <= set(other.values)


@dataclass(frozen=True)
class Contract:
    inputs: dict[str, Kind]
    required: frozenset[str]
    outputs: dict[str, Kind]
    # Outputs that always have a value.
    certain: frozenset[str]
    # Outputs that another agent always gives, if it answers at all.
    promised: frozenset[str] = frozenset()
    # Whether inputs it does not know are ignored, not refused.
    takes_more: bool = True

    @property
    def given(self) -> frozenset[str]:
        return self.certain | self.promised


def kind_of_field(field: StateField) -> Kind:
    if field.values is not None:
        return Kind(frozenset({"string"}), tuple(field.values))
    return Kind(frozenset({field.type}))


def schema_of_field(field: StateField) -> Schema:
    if field.values is not None:
        return {"type": "string", "enum": sorted(field.values)}
    return {"type": field.type}


def ask(card: Slug) -> str:
    """What the call to another agent is named. From there on it is handled like a tool."""
    return "ask_" + card.replace("-", "_")


def called(step: Step) -> list[str]:
    """What a step calls, in order."""
    if isinstance(step, ToolsStep):
        return step.use
    return [ask(step.card)] if isinstance(step, AgentStep) else []


def kind_of_schema(schema: Schema, root: Schema) -> Kind:
    if reference := schema.get("$ref"):
        target: Any = root
        for part in reference.removeprefix("#/").split("/"):
            target = target.get(part, {})
        return kind_of_schema(target, root)
    choices = schema.get("anyOf") or schema.get("oneOf")
    if choices:
        kinds = [kind_of_schema(choice, root) for choice in choices]
        nullable = any(kind.nullable for kind in kinds)
        kinds = [kind for kind in kinds if kind != Kind(nullable=True)]
        if len(kinds) == 1:
            return Kind(kinds[0].types, kinds[0].values, nullable)
        known = all(kind.types for kind in kinds)
        types = frozenset[str]().union(*(kind.types for kind in kinds)) if known else frozenset()
        return Kind(types, None, nullable)
    values = [schema["const"]] if "const" in schema else schema.get("enum")
    if values is not None and all(isinstance(value, str) for value in values):
        return Kind(frozenset({"string"}), tuple(sorted(values)))
    written = schema.get("type", [])
    names = {written} if isinstance(written, str) else set(written)
    return Kind(frozenset(names - {"null"}), None, "null" in names)


def load_tools(spec: NormalSpec, folder: Path) -> tuple[dict[str, Schema], list[str]]:
    """The tools the spec uses, as their servers described them."""
    tools: dict[str, Schema] = {}
    problems: list[str] = []
    for server in sorted({tool.server for tool in spec.tools.values()}):
        path = folder / "tools" / f"{server}.json"
        try:
            listed = {tool["name"]: tool for tool in json.loads(path.read_bytes())["tools"]}
        except FileNotFoundError:
            problems.append(f"tools/{server}.json not found: save it with forge fetch-tools")
            continue
        except (ValueError, KeyError, TypeError):
            problems.append(f"tools/{server}.json is not a list of tools")
            continue
        for tool in spec.tools.values():
            if tool.server != server:
                continue
            if tool.name not in listed:
                problems.append(f'the server "{server}" has no tool "{tool.name}"')
                continue
            tools[tool.name] = listed[tool.name]
    return tools, problems


def load_cards(spec: NormalSpec, folder: Path) -> tuple[dict[str, Schema], list[str]]:
    """What the other agents take and give back, as their cards said."""
    cards: dict[str, Schema] = {}
    problems: list[str] = []
    for name in sorted({s.card for s in spec.steps.values() if isinstance(s, AgentStep)}):
        try:
            card = json.loads((folder / "cards" / f"{name}.json").read_bytes())
            if card["name"] != name or not {"inputSchema", "outputSchema"} <= card.keys():
                raise ValueError
        except FileNotFoundError:
            problems.append(f"cards/{name}.json not found: save it with forge fetch-card")
        except (ValueError, KeyError, TypeError):
            problems.append(f'cards/{name}.json is not the contract of an agent called "{name}"')
        else:
            cards[name] = card
    return cards, problems


def load_features(spec: NormalSpec, folder: Path) -> tuple[list[Schema], list[str]]:
    """The features the spec uses, as the context store defined them."""
    if not spec.context.features:
        return [], []
    try:
        listed = {each["name"]: each for each in json.loads(_read(folder))["features"]}
        parts = {"type", "by", "max_age", "version"}
        if any(not parts <= each.keys() for each in listed.values()):
            raise ValueError
    except FileNotFoundError:
        return [], ["features.json not found: save it with forge fetch-features"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return [], ["features.json is not a list of features"]
    names = spec.context.features
    problems = [f'the context store has no feature "{n}"' for n in names if n not in listed]
    return [listed[name] for name in names if name in listed], problems


def _read(folder: Path) -> bytes:
    return (folder / "features.json").read_bytes()


def contract_of_card(card: Schema) -> Contract:
    """Nothing is certain, because another agent may not answer."""
    contract = contract_of(card)
    key = {KEY: Kind(frozenset({"string"}))}
    return Contract(
        {**contract.inputs, **key},
        contract.required | {KEY},
        contract.outputs,
        frozenset(),
        contract.certain,
        contract.takes_more,
    )


def contracts_of(tools: dict[str, Schema], cards: dict[str, Schema]) -> dict[str, Contract]:
    """The contract of everything a step can call, by the name it is called under."""
    return {name: contract_of(tool) for name, tool in tools.items()} | {
        ask(name): contract_of_card(card) for name, card in cards.items()
    }


def contract_of(tool: Schema) -> Contract:
    takes, returns = tool["inputSchema"], tool.get("outputSchema") or {}
    inputs = {n: kind_of_schema(s, takes) for n, s in takes.get("properties", {}).items()}
    outputs = {n: kind_of_schema(s, returns) for n, s in returns.get("properties", {}).items()}
    always = [n for n in returns.get("required", []) if n in outputs and not outputs[n].nullable]
    return Contract(
        inputs,
        frozenset(takes.get("required", [])),
        outputs,
        frozenset(always),
        takes_more=takes.get("additionalProperties") is not False,
    )


def fetch(url: str) -> dict[str, Any]:
    """Ask a running MCP server for its tools."""
    return {"tools": McpServer(url).tools()}


def fetch_features(url: str) -> dict[str, Any]:
    """Ask a running context store what its features are."""
    return {"features": sorted(ContextStore(url).definitions(), key=lambda each: each["name"])}


def fetch_card(url: str) -> dict[str, Any]:
    """Ask a running agent what it takes and gives back."""
    try:
        found = Agent(url, lambda: "").contract()
    except Exception as error:
        raise ValueError(f"cannot read the card at {url}: {error}") from error
    if found is None:
        raise ValueError(f"the card at {url} does not say exactly what the agent takes and returns")
    return found
