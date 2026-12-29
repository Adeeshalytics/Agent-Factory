"""Checks a case's state by name, every time a step reads or writes it.

LangGraph itself checks nothing here. After an upgrade, a renamed field would arrive empty and a
narrowed one would keep a value the new release forbids, both without an error.
"""

import logging
from collections.abc import Mapping
from copy import deepcopy
from typing import Any, get_type_hints

from pydantic import TypeAdapter, ValidationError

log = logging.getLogger(__name__)


class StateError(ValueError):
    pass


class Fields:
    def __init__(self, state: type[Any], defaults: Mapping[str, Any] | None = None) -> None:
        self._types = {name: TypeAdapter[Any](t) for name, t in get_type_hints(state).items()}
        self._defaults = dict(defaults or {})

    def read(self, name: str, *sources: Mapping[str, Any]) -> Any:
        """The value from the first source that has it, or the default."""
        value = self.find(name, *sources)
        if value is None:
            raise StateError(f'the saved case has no "{name}"')
        return value

    def find(self, name: str, *sources: Mapping[str, Any]) -> Any:
        """Like read, but None if there is no value."""
        source = next((source for source in sources if name in source), {})
        if source.get(name) is not None:
            return self._valid("the saved case", name, source[name])
        return deepcopy(self._defaults.get(name))

    def known(self, state: Mapping[str, Any]) -> dict[str, Any]:
        """Every field that has a value."""
        values = {name: self.find(name, state) for name in self._types}
        return {name: value for name, value in values.items() if value is not None}

    def check(
        self, source: str, values: Any, *required: str, optional: tuple[str, ...] = ()
    ) -> Any:
        """Only the named fields, each with a value its type allows.

        An optional field without a value becomes None, which clears what an earlier round of a
        loop left there.
        """
        if not isinstance(values, Mapping):
            raise StateError(f"{source} returned no named values")
        checked: dict[str, Any] = {}
        for name in (*required, *optional):
            if values.get(name) is not None:
                checked[name] = self._valid(source, name, values[name])
            elif name in required:
                raise StateError(f'{source} returned no "{name}"')
            else:
                checked[name] = None
        return checked

    def from_agent(
        self, agent: str, values: Any, *promised: str, optional: tuple[str, ...] = ()
    ) -> Any:
        """What another agent said. No value at all unless the whole answer is as agreed."""
        try:
            return self.check(agent, values, *promised, optional=optional)
        except StateError as error:
            log.warning("going on without %s: %s", agent, error)
            return dict.fromkeys((*promised, *optional))

    def missing(self, state: Mapping[str, Any], agents: Mapping[str, list[str]]) -> list[str]:
        """The agents that have not given the fields they are asked for."""
        return [
            agent
            for agent, names in agents.items()
            if any(self.find(name, state) is None for name in names)
        ]

    def schema(self, *names: str) -> dict[str, Any]:
        """The JSON schema of an answer that holds exactly these fields."""
        return {
            "title": "answer",
            "type": "object",
            "properties": {name: self._types[name].json_schema() for name in names},
            "required": list(names),
            "additionalProperties": False,
        }

    def _valid(self, source: str, name: str, value: Any) -> Any:
        try:
            return self._types[name].validate_python(value, strict=True)
        except ValidationError as error:
            # The value stays out of the message, because it may be personal data.
            reason = error.errors(include_input=False)[0]["msg"]
            raise StateError(f'{source} has a wrong "{name}": {reason}') from None
