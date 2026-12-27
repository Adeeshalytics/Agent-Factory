"""Loads agent.yaml, or reports everything wrong with it."""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from pydantic import ValidationError

from forge.spec.checks import check
from forge.spec.models import AgentSpec, LlmStep
from forge.spec.normal import NormalSpec, normalise, prompt_path
from forge.spec.source import QUOTE_HINT, Issue, Source, SourceError, read_source
from forge.spec.source import Path as SpecPath


@dataclass(frozen=True)
class Problem:
    line: int
    message: str


class SpecError(Exception):
    def __init__(self, path: Path, problems: list[Problem]) -> None:
        self.path = path
        self.problems = sorted(problems, key=lambda problem: problem.line)
        super().__init__("\n".join(f"{path}:{p.line}: {p.message}" for p in self.problems))


def load_spec(path: Path) -> NormalSpec:
    try:
        source = read_source(path.read_bytes().decode("utf-8-sig"))
    except FileNotFoundError as error:
        raise SpecError(path, [Problem(1, "file not found")]) from error
    except OSError as error:
        raise SpecError(path, [Problem(1, f"cannot read the file: {error.strerror}")]) from error
    except UnicodeDecodeError as error:
        raise SpecError(path, [Problem(1, "the file is not UTF-8 text")]) from error
    except SourceError as error:
        raise SpecError(path, [Problem(error.line, error.message)]) from error

    try:
        spec = AgentSpec.model_validate(source.data)
    except ValidationError as error:
        raise _spec_error(path, source, _explain(error, source)) from error

    prompts: dict[str, bytes] = {}
    issues = [*check(spec), *_read_prompts(spec, path.parent, prompts)]
    if issues:
        raise _spec_error(path, source, issues)
    return normalise(spec, prompts)


def _spec_error(path: Path, source: Source, issues: list[Issue]) -> SpecError:
    return SpecError(path, [Problem(source.line(i.path), i.message) for i in issues])


def _read_prompts(spec: AgentSpec, folder: Path, prompts: dict[str, bytes]) -> Iterator[Issue]:
    root = folder.resolve()
    for index, step in enumerate(spec.steps):
        if not isinstance(step, LlmStep):
            continue
        at: SpecPath = ("steps", index, "prompt")
        written = step.prompt
        if "\\" in written:
            yield Issue(at, "use / in the prompt path, so it works on every system")
            continue
        if "\0" in written:
            yield Issue(at, "prompt file not found: the path contains a null character")
            continue
        file = (root / written).resolve()
        absolute = PurePosixPath(written).is_absolute() or PureWindowsPath(written).drive
        if absolute or ".." in PurePosixPath(written).parts or not file.is_relative_to(root):
            yield Issue(at, f'prompt "{written}" must be inside the folder of the spec')
            continue
        if not file.is_file():
            yield Issue(at, f'prompt file "{written}" not found')
            continue
        # Windows and macOS ignore case, so a wrong one would only fail later, on Linux.
        on_disk, path = file.relative_to(root).as_posix(), prompt_path(written)
        if on_disk != path and on_disk.lower() == path.lower():
            yield Issue(at, f'prompt file "{written}" is spelled "{on_disk}" on disk')
            continue
        text = file.read_bytes()
        if not text.strip():
            yield Issue(at, f'prompt file "{written}" is empty')
        prompts[prompt_path(written)] = text


def _explain(error: ValidationError, source: Source) -> list[Issue]:
    issues = []
    for detail in error.errors():
        path = _locate(detail["loc"], source.data)
        name = _describe(path)
        value = detail["input"]
        match detail["type"]:
            case "missing":
                message = f"missing {name}"
            case "extra_forbidden":
                message = f"unknown key {name}"
            case "value_error":
                message = str(detail["ctx"]["error"])
            case "union_tag_invalid":
                path = (*path, "type")
                message = f"unknown step type; use one of {detail['ctx']['expected_tags']}"
            case "union_tag_not_found":
                message = 'missing "type"'
            case "string_type" if value is not None and not isinstance(value, dict | list):
                message = f"{name} must be text; {QUOTE_HINT}"
            case "string_type":
                message = f"{name} must be text"
            case "dict_type" | "model_type" | "model_attributes_type":
                message = f"{name} must be a group of keys and values"
            case _:
                text = detail["msg"]
                message = f"{name}: {text[0].lower()}{text[1:]}"
        issues.append(Issue(path, message))
    return issues


def _describe(path: SpecPath) -> str:
    match path:
        case (*_, str(parent), int(index)):
            return f'item {index + 1} of "{parent}"'
        case (*_, name):
            return f'"{name}"'
        case _:
            return "the file"


def _locate(location: tuple[str | int, ...], data: Any) -> SpecPath:
    """Drop the parts Pydantic adds that are not in the file, such as the type of a step."""
    path: list[str | int] = []
    for position, part in enumerate(location):
        in_list = isinstance(data, list) and isinstance(part, int) and part < len(data)
        if in_list or (isinstance(data, dict) and part in data):
            data = data[part]
        elif position < len(location) - 1 or part == "[key]":
            continue
        path.append(part)
    return tuple(path)
