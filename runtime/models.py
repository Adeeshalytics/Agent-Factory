"""The language models an agent can use."""

import json
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from langchain_core.language_models import BaseChatModel
from pydantic import SecretStr

from runtime.tracing import span


class Model(Protocol):
    def answer(
        self, step: str, prompt: str, known: dict[str, Any], schema: dict[str, Any]
    ) -> Any: ...


class FakeModel:
    """Answers each step with a plain function, so tests are free and repeatable."""

    def __init__(self, answers: Mapping[str, Callable[[str, dict[str, Any]], Any]]) -> None:
        self._answers = answers

    def answer(self, step: str, prompt: str, known: dict[str, Any], schema: dict[str, Any]) -> Any:
        return self._answers[step](prompt, known)


class ChatModel:
    def __init__(self, client: BaseChatModel) -> None:
        self._client = client

    def answer(self, step: str, prompt: str, known: dict[str, Any], schema: dict[str, Any]) -> Any:
        # What is known about the case stays apart from the instructions, because it is only data.
        messages = [("system", prompt), ("human", json.dumps(known, ensure_ascii=False))]
        client = self._client.with_structured_output(schema, method="json_schema")
        with span("model", {"agent.step": step}):
            return client.invoke(messages)


@dataclass(frozen=True)
class ModelSettings:
    provider: Literal["fake", "ollama", "openai-compatible"]
    name: str
    temperature: float

    def connect(self, url: str, api_key: str = "unused") -> Model:
        """Both real providers speak the OpenAI protocol. For Ollama, the URL ends in /v1."""
        if self.provider == "fake":
            raise ValueError("the fake model has no server: pass a FakeModel instead")
        # Takes seconds to load, and the fake model does without it.
        from langchain_openai import ChatOpenAI

        return ChatModel(
            ChatOpenAI(
                model=self.name,
                temperature=self.temperature,
                base_url=url,
                api_key=SecretStr(api_key),
            )
        )


def redact(value: Any, names: Collection[str]) -> Any:
    """A copy without the named keys, at any depth."""
    if isinstance(value, dict):
        return {key: redact(item, names) for key, item in value.items() if key not in names}
    if isinstance(value, list):
        return [redact(item, names) for item in value]
    return value
