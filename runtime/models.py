"""The language models an agent can use."""

import json
import re
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from langchain_core.language_models import BaseChatModel
from pydantic import SecretStr

from runtime.limits import estimate, spent, tokens_for_answer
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
        question = (prompt, json.dumps(known, ensure_ascii=False))
        tokens_for_answer(*question)
        answer = self._answers[step](prompt, known)
        spent(estimate(*question, json.dumps(answer, default=str)))
        return answer


class ChatModel:
    def __init__(self, client: BaseChatModel) -> None:
        self._client = client

    def answer(self, step: str, prompt: str, known: dict[str, Any], schema: dict[str, Any]) -> Any:
        # What is known about the case stays apart from the instructions, because it is only data.
        data = json.dumps(known, ensure_ascii=False)
        messages = [("system", prompt), ("human", data)]
        left = tokens_for_answer(prompt, data)
        client = self._client
        if left is not None:
            # The provider stops an answer that is longer, so nobody pays for more.
            client = client.model_copy(update={"max_tokens": left})
        asked = client.with_structured_output(schema, method="json_schema", include_raw=True)
        with span("model", {"agent.step": step}):
            given: Any = asked.invoke(messages)
        used = getattr(given["raw"], "usage_metadata", None)
        # Also for an answer that is of no use.
        spent(used["total_tokens"] if used else estimate(prompt, data, str(given["raw"].content)))
        if given["parsing_error"]:
            raise given["parsing_error"]
        return given["parsed"]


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


HIDDEN = "[redacted]"
# Shorter values, like a country code, would also be found in harmless words.
SHORTEST = 5
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b")
_CARD = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")


def redact(value: Any, names: Collection[str]) -> Any:
    """A copy without the named keys, at any depth.

    What they held is also masked where another text repeats it, like the note of a payment.
    IBANs and card numbers are masked in every text.
    """
    held = {str(each) for each in _held(value, names) if len(str(each)) >= SHORTEST}
    known = re.compile("|".join(map(re.escape, sorted(held, key=len, reverse=True))) or "(?!)")
    return _redacted(value, names, known)


def _redacted(value: Any, names: Collection[str], known: re.Pattern[str]) -> Any:
    if isinstance(value, dict):
        return {k: _redacted(item, names, known) for k, item in value.items() if k not in names}
    if isinstance(value, list):
        return [_redacted(item, names, known) for item in value]
    if isinstance(value, str):
        text = _IBAN.sub(_mask_iban, known.sub(HIDDEN, value))
        return _CARD.sub(lambda found: HIDDEN if _is_card(found[0]) else found[0], text)
    return value


def _held(value: Any, names: Collection[str], inside: bool = False) -> Iterator[Any]:
    """Every text and number under the named keys."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _held(item, names, inside or key in names)
    elif isinstance(value, list):
        for item in value:
            yield from _held(item, names, inside)
    elif inside and isinstance(value, str | int | float) and not isinstance(value, bool):
        yield value


def _mask_iban(found: re.Match[str]) -> str:
    """The words after an IBAN may look like a part of it, so its end is where the sum is right."""
    text = found[0]
    for end in range(len(text), 14, -1):
        plain = text[:end].replace(" ", "")
        if len(plain) >= 15 and text[end - 1] != " ":
            moved = plain[4:] + plain[:4]
            if int("".join(str(int(each, 36)) for each in moved)) % 97 == 1:
                return HIDDEN + text[end:]
    return text


def _is_card(text: str) -> bool:
    """The check that every card number passes, and one in ten other numbers."""
    digits = [int(each) for each in text if each.isdigit()][::-1]
    doubled = (sum(divmod(2 * each, 10)) for each in digits[1::2])
    return (sum(digits[::2]) + sum(doubled)) % 10 == 0
