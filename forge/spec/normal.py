"""The normalised spec: one form for every way of writing the same agent, and its hash."""

import hashlib
import json
from functools import cached_property
from pathlib import PurePosixPath

from pydantic import Field

from forge.spec.models import (
    AgentSpec,
    Api,
    Behaviour,
    Context,
    Guardrails,
    LlmStep,
    Model,
    Part,
    StateField,
    Step,
    Tool,
)


class NormalSpec(Part):
    api_version: str
    name: str
    version: str
    # Like behaviour below, left out while nobody has set it.
    description: str | None = Field(default=None, exclude_if=lambda value: value is None)
    model: Model
    state: dict[str, StateField]
    tools: dict[str, Tool]
    context: Context
    start: str
    steps: dict[str, Step]
    moves: dict[str, str]
    guardrails: Guardrails
    # Left out while nobody has set it, so that a hash made before it existed still holds.
    behaviour: Behaviour = Field(default=Behaviour(), exclude_if=lambda value: value == Behaviour())
    api: Api
    # SHA-256 of each prompt file, so a changed prompt is a changed spec.
    prompts: dict[str, str]

    def to_json(self) -> str:
        data = self.model_dump(mode="json")
        return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    @cached_property
    def hash(self) -> str:
        return "sha256:" + hashlib.sha256(self.to_json().encode()).hexdigest()


def prompt_path(written: str) -> str:
    return str(PurePosixPath(written))


def normalise(spec: AgentSpec, prompts: dict[str, bytes]) -> NormalSpec:
    """Sort everything whose order has no meaning. The order of `use` stays: calls run in it."""
    return NormalSpec(
        api_version=spec.api_version,
        name=spec.name,
        version=spec.version,
        description=spec.description,
        model=spec.model,
        state={name: _state_field(field) for name, field in spec.state.items()},
        tools={tool.name: tool for tool in spec.tools},
        context=spec.context.model_copy(update={"features": sorted(spec.context.features)}),
        start=spec.steps[0].id,
        steps={step.id: _step(step) for step in spec.steps},
        moves={move.from_: move.to for move in spec.moves},
        guardrails=spec.guardrails.model_copy(update={"redact": sorted(spec.guardrails.redact)}),
        behaviour=spec.behaviour,
        api=spec.api,
        prompts={
            path: hashlib.sha256(text.replace(b"\r\n", b"\n")).hexdigest()
            for path, text in prompts.items()
        },
    )


def _state_field(field: StateField) -> StateField:
    update: dict[str, object] = {}
    if field.values is not None:
        update["values"] = sorted(field.values)
    if field.type == "number" and isinstance(field.default, int):
        update["default"] = float(field.default)
    return field.model_copy(update=update)


def _step(step: Step) -> Step:
    update: dict[str, object] = {}
    if step.type in ("llm", "code"):
        update["output"] = sorted(step.output)
    if isinstance(step, LlmStep):
        update["prompt"] = prompt_path(step.prompt)
    return step.model_copy(update=update)
