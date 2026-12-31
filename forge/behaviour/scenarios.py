"""Reads scenarios: what a case is given, what the tools say, and what the agent must do."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from pydantic import Field, JsonValue, ValidationError

from forge.generate.contracts import ask
from forge.lock.release import Release
from forge.spec.load import Problem, SpecError, explain
from forge.spec.models import Identifier, Part, Slug
from forge.spec.source import Issue, SourceError, read_source
from runtime.context import CALL, SEARCH

FOLDER = "scenarios"

Result = dict[str, JsonValue]


class Expected(Part):
    # The final value of a state field, or a list of values that are all right.
    values: dict[Identifier, JsonValue] = {}
    calls: list[Identifier] = []
    never: list[Identifier] = []
    # Whether a person must be asked. Not judged if left out.
    asks: bool | None = None
    # Passages that the last model asked has to cite.
    cites: list[str] = []


class Scenario(Part):
    name: Slug
    # An upgrade is blocked if this fails even once.
    critical: bool = False
    given: dict[Identifier, JsonValue] = {}
    # What each tool returns. With a list, the first call gets the first result, and so on. Another
    # agent is here too, as ask_<card>. Nothing at all, {}, means that it did not answer. So are the
    # features, as read_context. One that is left out has no value. And so are the passages that are
    # found in the documents, as search_documents.
    tools: dict[Identifier, Result | list[Result]] = {}
    # What people answer, in order.
    answers: list[str] = []
    expect: Expected


class ScenarioFile(Part):
    scenarios: list[Scenario] = Field(min_length=1)


def load_scenarios(folder: Path, release: Release) -> list[Scenario]:
    """Every scenario of an agent, checked against the release that is about to be tested."""
    found: dict[str, Path] = {}
    scenarios = []
    for path in sorted((folder / FOLDER).glob("*.yaml")):
        for scenario in read_scenarios(path, release):
            if scenario.name in found:
                message = f'"{scenario.name}" is also in {found[scenario.name].name}'
                raise SpecError(path, [Problem(1, message)])
            found[scenario.name] = path
            scenarios.append(scenario)
    return scenarios


def read_scenarios(path: Path, release: Release) -> list[Scenario]:
    try:
        source = read_source(path.read_bytes().decode("utf-8-sig"))
        scenarios = ScenarioFile.model_validate(source.data).scenarios
    except UnicodeDecodeError as error:
        raise SpecError(path, [Problem(1, "the file is not UTF-8 text")]) from error
    except SourceError as error:
        raise SpecError(path, [Problem(error.line, error.message)]) from error
    except ValidationError as error:
        issues = explain(error, source)
    else:
        issues = [
            Issue(("scenarios", index, *issue.path), issue.message)
            for index, scenario in enumerate(scenarios)
            for issue in _check(scenario, release)
        ]
    if issues:
        raise SpecError(path, [Problem(source.line(i.path), i.message) for i in issues])
    return scenarios


def _features(names: list[str]) -> dict[str, Any]:
    """Each with a value, a reason why it is not usable, or both."""
    feature = {
        "type": "object",
        "properties": {"value": {"type": ["number", "boolean"]}, "unusable": {"type": "string"}},
        "minProperties": 1,
        "additionalProperties": False,
    }
    known = dict.fromkeys(names, feature)
    return {"type": "object", "properties": known, "additionalProperties": False}


PASSAGES: dict[str, Any] = {
    "type": "object",
    "properties": {
        "passages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": dict.fromkeys(("id", "title", "section", "text"), {"type": "string"}),
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["passages"],
    "additionalProperties": False,
}


def _check(scenario: Scenario, release: Release) -> Iterator[Issue]:
    """A misspelt name under "never" would otherwise pass for good."""
    state = release.spec.state
    agents = {ask(name): card for name, card in release.agents.items()}
    schemas = {**release.tools, **agents}
    if release.features:
        schemas[CALL] = {"outputSchema": _features(sorted(release.features))}
    if release.spec.context.documents:
        schemas[SEARCH] = {"outputSchema": PASSAGES}
    shown = str(scenario.tools.get(SEARCH))
    for passage in scenario.expect.cites:
        if repr(passage) not in shown:
            yield Issue(("expect", "cites"), f'{SEARCH} does not return a passage "{passage}"')
    needed = {name for name, field in state.items() if field.required and field.default is None}
    for name in sorted(needed - scenario.given.keys()):
        yield Issue(("given",), f'"{name}" is missing')
    for name in scenario.given:
        if name not in state or not state[name].required:
            yield Issue(("given", name), f'a case is not given "{name}"')
    for name, wanted in scenario.expect.values.items():
        at = ("expect", "values", name)
        if name not in state:
            yield Issue(at, f'there is no state field "{name}"')
        elif allowed := state[name].values:
            for value in wanted if isinstance(wanted, list) else [wanted]:
                if value not in allowed:
                    yield Issue(at, f'"{name}" is never "{value}"')
    for place, names in (("calls", scenario.expect.calls), ("never", scenario.expect.never)):
        for name in names:
            if name not in schemas:
                yield Issue(("expect", place), f'there is no tool "{name}"')
    for name, results in scenario.tools.items():
        if name not in schemas:
            yield Issue(("tools", name), f'there is no tool "{name}"')
            continue
        schema: Any = schemas[name].get("outputSchema") or {}
        validator = Draft202012Validator(schema)
        for result in results if isinstance(results, list) else [results]:
            if name in agents and result == {}:
                continue  # The other agent gave no answer.
            if problem := next(validator.iter_errors(result), None):
                where = ".".join(map(str, problem.absolute_path)) or "the result"
                message = f"{name} cannot return this: {where}: {problem.message}"
                yield Issue(("tools", name), message)
