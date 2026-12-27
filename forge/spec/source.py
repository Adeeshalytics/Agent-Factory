"""Reads YAML into plain data and remembers the line each value came from."""

from dataclasses import dataclass, field
from typing import Any

import yaml

Path = tuple[str | int, ...]

QUOTE_HINT = (
    "put it in quotes, because YAML reads yes, no, on, off and plain numbers as other types"
)


@dataclass(frozen=True)
class Issue:
    """Something wrong at a place in the spec."""

    path: Path
    message: str


class SourceError(Exception):
    def __init__(self, line: int, message: str) -> None:
        super().__init__(message)
        self.line = line
        self.message = message


@dataclass
class Source:
    data: Any
    lines: dict[Path, int] = field(default_factory=dict)

    def line(self, path: Path) -> int:
        """The line of a value, or of the closest parent when the value is missing."""
        while path and path not in self.lines:
            path = path[:-1]
        return self.lines.get(path, 1)


def read_source(text: str) -> Source:
    loader = yaml.SafeLoader("")
    try:
        loader = yaml.SafeLoader(text)
        _refuse_anchors_and_tags(text)
        node = loader.get_single_node()
        if node is None:
            raise SourceError(1, "the file is empty")
        source = Source(None, {(): node.start_mark.line + 1})
        source.data = _build(loader, node, (), source.lines)
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark or error.context_mark
        reason = error.problem or error.context
        opened = error.context_mark
        if opened and mark and opened.line != mark.line:
            reason = f"{reason}, in the part that starts on line {opened.line + 1}"
        raise SourceError(mark.line + 1 if mark else 1, f"not valid YAML: {reason}") from error
    except (yaml.YAMLError, ValueError) as error:
        reason = str(error).splitlines()[0]
        raise SourceError(1, f"not valid YAML: {reason}") from error
    except RecursionError as error:
        raise SourceError(1, "not valid YAML: nested too deeply") from error
    finally:
        loader.dispose()
    if not isinstance(source.data, dict):
        raise SourceError(1, "the file must be a mapping of keys to values")
    return source


def _refuse_anchors_and_tags(text: str) -> None:
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        if getattr(event, "anchor", None) and event.start_mark:
            raise SourceError(
                event.start_mark.line + 1, "anchors and aliases are not supported; repeat the value"
            )
        if getattr(event, "tag", None) and event.start_mark:
            raise SourceError(event.start_mark.line + 1, "YAML tags (!) are not supported")


def _build(loader: yaml.SafeLoader, node: yaml.Node, path: Path, lines: dict[Path, int]) -> Any:
    if isinstance(node, yaml.SequenceNode):
        items = []
        for index, child in enumerate(node.value):
            lines[(*path, index)] = child.start_mark.line + 1
            items.append(_build(loader, child, (*path, index), lines))
        return items
    if isinstance(node, yaml.MappingNode):
        result: dict[str, Any] = {}
        for key_node, value_node in node.value:
            line = key_node.start_mark.line + 1
            if not isinstance(key_node, yaml.ScalarNode):
                raise SourceError(line, "keys must be text, not a list or a mapping")
            if key_node.value == "<<":
                raise SourceError(line, 'merging with "<<" is not supported; repeat the values')
            key = _scalar(loader, key_node)
            if not isinstance(key, str):
                raise SourceError(line, f"the key {key_node.value} is not text; {QUOTE_HINT}")
            if key in result:
                raise SourceError(line, f'"{key}" appears twice')
            lines[(*path, key)] = line
            result[key] = _build(loader, value_node, (*path, key), lines)
        return result
    return _scalar(loader, node)


def _scalar(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
    try:
        return loader.construct_object(node)
    except ValueError as error:  # an impossible date, or a number too long to read
        raise SourceError(node.start_mark.line + 1, f"not a usable value: {error}") from error
