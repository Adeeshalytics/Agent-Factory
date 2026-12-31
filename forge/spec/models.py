"""The shape of agent.yaml. Rules that span several parts of the file live in checks.py."""

import json
import keyword
import re
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    model_validator,
)

END = "end"


def _usable_in_python(name: str) -> str:
    if keyword.iskeyword(name):
        raise ValueError(f'"{name}" is a reserved word in Python; choose another name')
    return name


def _pattern(pattern: str, hint: str) -> AfterValidator:
    compiled = re.compile(pattern)

    def check(value: str) -> str:
        if not compiled.fullmatch(value):
            raise ValueError(f'"{value}" must be {hint}')
        return value

    return AfterValidator(check)


Text = Annotated[str, StringConstraints(min_length=1)]
Identifier = Annotated[
    str,
    _pattern(r"[a-z][a-z0-9_]*", "lower-case letters, digits and underscores, letter first"),
    AfterValidator(_usable_in_python),
]
Slug = Annotated[
    str, _pattern(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", "lower-case words joined by hyphens")
]
Version = Annotated[
    str,
    _pattern(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", "three numbers, such as 1.2.3"),
]
RateLimit = Annotated[
    str, _pattern(r"[1-9][0-9]*/(second|minute|hour)", "a count and a period, such as 60/minute")
]
Function = Annotated[
    str,
    _pattern(
        r"[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)+", "a module and function, such as checks.is_open"
    ),
]


FieldPath = Annotated[
    str,
    _pattern(r"[a-z][a-z0-9_]*(\.[A-Za-z0-9_]+)*", "a state field and a part, such as customer.id"),
]


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, populate_by_name=True)


class Model(Part):
    provider: Literal["ollama", "openai-compatible", "h2ogpte", "fake"]
    name: Text
    temperature: float = Field(default=0.0, ge=0, le=2, allow_inf_nan=False)


class StateField(Part):
    type: Literal["string", "integer", "number", "boolean", "object", "array", "enum"]
    values: list[Text] | None = None
    required: bool = False
    default: JsonValue = None

    @model_validator(mode="after")
    def _values_and_default_fit_the_type(self) -> Self:
        if self.type == "enum" and not self.values:
            raise ValueError("an enum needs a list of values")
        if self.type != "enum" and self.values is not None:
            raise ValueError("only an enum can have values")
        if self.default is not None and not self._accepts(self.default):
            wanted = f"one of {', '.join(self.values)}" if self.values else f"of type {self.type}"
            raise ValueError(f"default must be {wanted}")
        return self

    def _accepts(self, value: JsonValue) -> bool:
        if self.type == "enum":
            return value in (self.values or [])
        if self.type in ("integer", "number"):
            kinds = int if self.type == "integer" else (int, float)
            return isinstance(value, kinds) and not isinstance(value, bool) and _is_json(value)
        kind = {"string": str, "boolean": bool, "object": dict, "array": list}[self.type]
        return isinstance(value, kind) and _is_json(value)


def _is_json(value: JsonValue) -> bool:
    """False for infinity and "not a number", which JSON cannot hold."""
    try:
        json.dumps(value, allow_nan=False)
    except ValueError:
        return False
    return True


class Tool(Part):
    name: Identifier
    server: Slug
    access: Literal["read", "write"]
    approval: Identifier | None = None


class Documents(Part):
    collection: Slug
    top_k: int = Field(default=5, gt=0, le=20)
    # What to look for. {transactions.note} stands for what the state holds there.
    query: Text | None = Field(default=None, exclude_if=lambda value: value is None)


class Context(Part):
    features: list[Identifier] = []
    # Where the state holds what features are looked up by, such as customer_id: customer.id.
    # Without an entry, it is the state field of the same name.
    keys: dict[Identifier, FieldPath] = Field(default={}, exclude_if=lambda value: not value)
    documents: Documents | None = None


class ToolsStep(Part):
    id: Identifier
    type: Literal["tools"]
    use: list[Identifier] = Field(min_length=1)
    next: Identifier


class AgentStep(Part):
    id: Identifier
    type: Literal["agent"]
    card: Slug
    next: Identifier


class LlmStep(Part):
    id: Identifier
    type: Literal["llm"]
    prompt: Text
    output: list[Identifier] = Field(min_length=1)
    next: Identifier


class CodeStep(Part):
    id: Identifier
    type: Literal["code"]
    function: Function
    output: list[Identifier] = []
    next: Identifier


class ApprovalStep(Part):
    id: Identifier
    type: Literal["approval"]
    output: list[Identifier] = Field(min_length=1, max_length=1)
    routes: dict[str, Identifier] = Field(min_length=1)


Step = Annotated[
    ToolsStep | AgentStep | LlmStep | CodeStep | ApprovalStep, Field(discriminator="type")
]


class Move(Part):
    from_: Identifier = Field(alias="from")
    to: Identifier


class Guardrails(Part):
    max_steps: int = Field(default=20, gt=0)
    max_tokens: int = Field(default=8000, gt=0)
    # How long a case may work without a pause. Waiting for a person does not count. Left out of a
    # lock while nobody has set it, so that a hash made before it existed still holds.
    max_seconds: int = Field(default=300, gt=0, exclude_if=lambda value: value == 300)
    redact: list[Identifier] = []


class Behaviour(Part):
    """When a release that answers differently is still good enough."""

    runs: int = Field(default=5, ge=1, le=100)
    # How many points the pass rate of all scenario runs may fall.
    max_drop: float = Field(default=5, ge=0, le=100, allow_inf_nan=False)


class Scopes(Part):
    start: Text = "cases.write"
    approve: Text = "cases.approve"


class Api(Part):
    scopes: Scopes = Scopes()
    rate_limit: RateLimit = "60/minute"


class AgentSpec(Part):
    api_version: Literal["agent/v1"] = Field(alias="apiVersion")
    name: Slug
    version: Version
    # What the agent does, for whoever finds its card.
    description: Text | None = None
    model: Model
    state: dict[Identifier, StateField] = Field(min_length=1)
    tools: list[Tool] = []
    context: Context = Context()
    steps: list[Step] = Field(min_length=1)
    moves: list[Move] = []
    guardrails: Guardrails = Guardrails()
    behaviour: Behaviour = Behaviour()
    api: Api = Api()


def targets(step: Step) -> list[str]:
    """Every step that can run directly after this one."""
    if isinstance(step, ApprovalStep):
        return list(dict.fromkeys(step.routes.values()))
    return [step.next]
