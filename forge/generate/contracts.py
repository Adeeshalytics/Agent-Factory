"""What each tool takes and returns, saved from its MCP server so a build needs no network."""

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp import Client

from forge.spec.models import StateField
from forge.spec.normal import NormalSpec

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


def kind_of_field(field: StateField) -> Kind:
    if field.values is not None:
        return Kind(frozenset({"string"}), tuple(field.values))
    return Kind(frozenset({field.type}))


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


def contract_of(tool: Schema) -> Contract:
    takes, returns = tool["inputSchema"], tool.get("outputSchema") or {}
    inputs = {n: kind_of_schema(s, takes) for n, s in takes.get("properties", {}).items()}
    outputs = {n: kind_of_schema(s, returns) for n, s in returns.get("properties", {}).items()}
    always = [n for n in returns.get("required", []) if n in outputs and not outputs[n].nullable]
    return Contract(inputs, frozenset(takes.get("required", [])), outputs, frozenset(always))


def fetch(url: str) -> dict[str, Any]:
    """Ask a running MCP server for its tools."""
    return asyncio.run(_fetch(url))


async def _fetch(url: str) -> dict[str, Any]:
    tools = []
    async with Client(url, read_timeout_seconds=30, keep_open_on_network_error=True) as client:
        cursor = None
        while True:
            page = await client.list_tools(cursor=cursor)
            tools += page.tools
            cursor = page.next_cursor
            if cursor is None:
                break
    return {
        "tools": [
            {
                "name": tool.name,
                "description": tool.description or "",
                "inputSchema": tool.input_schema,
                "outputSchema": tool.output_schema,
            }
            for tool in sorted(tools, key=lambda tool: tool.name)
        ]
    }
