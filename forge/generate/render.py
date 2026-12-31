"""Fills in the templates. The same spec and tool contracts always give the same text."""

import json
import subprocess
import sys
import tempfile
from collections import deque
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined

from forge.generate import sdk
from forge.generate.api import agent_card, openapi
from forge.generate.bind import Bound, in_order
from forge.generate.contracts import KEY, Contract, Kind, Schema, ask, kind_of_field
from forge.spec.models import END, AgentStep, ApprovalStep, CodeStep, LlmStep, ToolsStep
from forge.spec.normal import NormalSpec

FILES = (
    "__init__.py",
    "graph.py",
    "nodes.py",
    "prompts.py",
    "settings.py",
    "state.py",
    "test_graph.py",
    "tools.py",
)

# Next to the package: what other programs need to call the agent.
SDK = "sdk"

PYTHON_TYPES = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "object": "dict[str, Any]",
    "array": "list[Any]",
}
SAMPLES = {"string": "sample", "integer": 1, "number": 1.5, "boolean": True, "object": {}}


def render(
    spec: NormalSpec,
    prompts: dict[str, str],
    contracts: dict[str, Contract],
    bound: Bound,
    results: list[str],
    features: list[Schema],
) -> dict[str, str]:
    """Every file by its path next to agent.yaml."""
    environment = Environment(
        loader=PackageLoader("forge.generate"),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        autoescape=False,
    )
    environment.filters |= {"literal": literal, "text_block": text_block, "camel": camel}
    environment.filters |= {"python_type": sdk.python_type, "typescript_type": sdk.typescript_type}
    steps = in_order(spec)
    state = {name: spec.state[name] for name in sorted(spec.state)}
    samples = {name: sample(kind_of_field(field)) for name, field in state.items()}
    values = {
        "spec": spec,
        "steps": steps,
        "end": END,
        "key": KEY,
        "state_types": {name: python_type(kind_of_field(f)) for name, f in state.items()},
        "defaults": {n: f.default for n, f in state.items() if f.default is not None},
        "start_values": {n: samples[n] for n, field in state.items() if field.required},
        "samples": samples,
        "calls": bound.calls,
        "shown": bound.shown,
        "tools": [_tool(name, spec, contracts[name], samples) for name in sorted(contracts)],
        "missing": bound.missing,
        "writes": sorted(name for name, tool in spec.tools.items() if tool.access == "write"),
        "prompts": {step.id: prompts[step.prompt] for step in steps if isinstance(step, LlmStep)},
        "paths": paths(spec),
        "features": [{n: v for n, v in each.items() if n != "description"} for each in features],
        "keys": {
            name: spec.context.keys.get(name, name).split(".")
            for name in sorted({each["by"] for each in features})
        },
        "documents": spec.context.documents,
        "llm_steps": [step for step in steps if isinstance(step, LlmStep)],
        "code_steps": [step for step in steps if isinstance(step, CodeStep)],
    }
    api = openapi(spec, bound, results)
    client = sdk.parts(api)
    package = spec.name.replace("-", "_")
    texts = {n: environment.get_template(f"{n}.jinja").render(values) for n in FILES}
    texts[f"{package}_client.py"] = environment.get_template("client.py.jinja").render(client)
    texts = _tidy(texts)
    library = texts.pop(f"{package}_client.py")
    return {
        **{f"{package}/{name}": text for name, text in texts.items()},
        f"{package}/agent_card.json": _json(agent_card(spec, bound, results)),
        f"{package}/openapi.json": _json(api),
        f"{SDK}/{package}_client.py": library,
        f"{SDK}/{package}_client.ts": environment.get_template("client.ts.jinja").render(client),
    }


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def literal(value: Any) -> str:
    """The value as Python source."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\x7f")
    if isinstance(value, list | tuple):
        return "[" + ", ".join(literal(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{literal(k)}: {literal(v)}" for k, v in value.items()) + "}"
    return repr(value)


def text_block(text: str) -> str:
    """Long text as a readable triple-quoted string."""
    escaped = text.replace("\\", "\\\\").replace('"""', '\\"\\"\\"').replace("\0", "\\0")
    escaped = escaped.replace("\r", "\\r")
    if escaped.endswith('"'):
        escaped = escaped[:-1] + '\\"'
    return f'"""{escaped}"""'


def camel(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_"))


def python_type(kind: Kind) -> str:
    if kind.values is not None:
        name = f"Literal[{', '.join(literal(value) for value in kind.values)}]"
    elif len(kind.types) == 1:
        name = PYTHON_TYPES.get(next(iter(kind.types)), "Any")
    else:
        name = "Any"
    return f"{name} | None" if kind.nullable and name != "Any" else name


def paths(spec: NormalSpec) -> list[dict[str, Any]]:
    """For every answer of every approval, the shortest case that gives it and then finishes."""
    approvals = [step for step in in_order(spec) if isinstance(step, ApprovalStep)]
    routes = [(step.id, answer) for step in approvals for answer in sorted(step.routes)]
    found: list[dict[str, Any]] = []
    for name, answer in routes:
        before = _walk(spec, spec.start, name)
        after = _walk(spec, _next(spec, name, answer), END)
        path = _describe(spec, [*before, (name, answer), *after])
        if path not in found:
            found.append(path)
    return found or [_describe(spec, _walk(spec, spec.start, END))]


Walk = list[tuple[str, str | None]]


def _walk(spec: NormalSpec, start: str, goal: str) -> Walk:
    """The shortest way from one step to another, with the answers it takes."""
    queue: deque[tuple[str, Walk]] = deque([(start, [])])
    seen = {start}
    while queue:
        name, walked = queue.popleft()
        if name == goal:
            return walked
        step = spec.steps[name]
        answers = sorted(step.routes) if isinstance(step, ApprovalStep) else [None]
        for answer in answers:
            after = _next(spec, name, answer)
            if after not in seen and (after != END or goal == END):
                seen.add(after)
                queue.append((after, [*walked, (name, answer)]))
    raise AssertionError(f"the validator let through a spec with no way from {start} to {goal}")


def _next(spec: NormalSpec, name: str, answer: str | None) -> str:
    step = spec.steps[name]
    if isinstance(step, ApprovalStep):
        assert answer is not None
        return step.routes[answer]
    return step.next


def _describe(spec: NormalSpec, walk: Walk) -> dict[str, Any]:
    writes = []
    for name, _ in walk:
        step = spec.steps[name]
        if isinstance(step, ToolsStep):
            writes += [tool for tool in step.use if spec.tools[tool].access == "write"]
    return {
        "answers": [answer for _, answer in walk if answer is not None],
        "steps": [name for name, _ in walk],
        "writes": writes,
    }


def _tool(
    name: str, spec: NormalSpec, contract: Contract, samples: dict[str, Any]
) -> dict[str, Any]:
    used = [n for n in sorted(contract.inputs) if n in spec.state or n == KEY]
    cards = {ask(s.card): s.card for s in spec.steps.values() if isinstance(s, AgentStep)}
    return {
        "name": name,
        "server": cards[name] if name in cards else spec.tools[name].server,
        "inputs": [
            {
                "name": n,
                "type": python_type(contract.inputs[n]),
                "required": n in contract.required or n == KEY,
            }
            for n in sorted(used, key=lambda n: (n not in contract.required and n != KEY, n))
        ],
        "outputs": [
            {"name": n, "type": python_type(contract.outputs[n]), "certain": n in contract.certain}
            for n in sorted(contract.outputs)
            if n in spec.state
        ],
        "sample": {n: samples[n] for n in sorted(contract.outputs) if n in spec.state},
    }


def sample(kind: Kind) -> Any:
    return kind.values[0] if kind.values else SAMPLES.get(next(iter(kind.types)), [])


def _tidy(files: dict[str, str]) -> dict[str, str]:
    """Drop unused imports and format, so the templates can stay simple."""
    ruff = [sys.executable, "-m", "ruff"]
    options = ["--isolated", "--no-cache", "--quiet", "--line-length=100"]
    lint = ["--fix", "--select=F401,I", '--config=lint.isort.known-first-party=["runtime"]']
    layout = ["--config=format.skip-magic-trailing-comma=true"]
    with tempfile.TemporaryDirectory() as folder:
        for name, text in files.items():
            (Path(folder) / name).write_text(text, encoding="utf-8", newline="\n")
        subprocess.run([*ruff, "check", *options, *lint, folder], check=True)
        subprocess.run([*ruff, "format", *options, *layout, folder], check=True)
        return {name: (Path(folder) / name).read_bytes().decode() for name in files}
