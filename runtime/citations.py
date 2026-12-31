"""Checks what a model says about documents against the documents themselves.

Plain code, because a second model could be talked round like the first. It proves that a
passage was found for this case and holds the quoted words. Whether they support the claim, a person
has to judge, who sees both.
"""

from collections.abc import Mapping, Sequence
from typing import Any

# The name in the model's answer.
CITATIONS = "citations"
# A shorter quote could be in any text.
SHORTEST = 3

_TEXT = {"type": "string"}
_SCHEMA = {
    "type": "array",
    "description": "Every statement about the documents, with the words it rests on. May be empty",
    "items": {
        "type": "object",
        "properties": {
            "claim": {**_TEXT, "description": "What the documents say about this case"},
            "passage": {**_TEXT, "description": "The id of the passage"},
            "quote": {**_TEXT, "description": "Words copied from the passage without a change"},
        },
        "required": ["claim", "passage", "quote"],
        "additionalProperties": False,
    },
}


def with_citations(schema: Mapping[str, Any]) -> dict[str, Any]:
    """The schema of an answer that has to cite, too."""
    return {
        **schema,
        "properties": {**schema["properties"], CITATIONS: _SCHEMA},
        "required": [*schema["required"], CITATIONS],
    }


def checked(passages: Sequence[Mapping[str, Any]], given: Any) -> dict[str, list[dict[str, str]]]:
    """The citations that hold, and why the others were dropped. A dropped claim is not repeated."""
    texts = {each["id"]: _words(each["text"]) for each in passages}
    kept, dropped = [], []
    for each in [] if given is None else given if isinstance(given, list) else [given]:
        found = {n: each.get(n) for n in _PARTS} if isinstance(each, Mapping) else {}
        if reason := _wrong(found, texts):
            dropped.append({"reason": reason})
        else:
            kept.append({name: str(value) for name, value in found.items()})
    return {"kept": kept, "dropped": dropped}


_PARTS = ("claim", "passage", "quote")


def _wrong(found: Mapping[str, Any], texts: Mapping[str, list[str]]) -> str | None:
    values = [found.get(name) for name in _PARTS]
    if not all(isinstance(value, str) for value in values) or not found["claim"].strip():
        return "it is not a complete citation"
    if found["passage"] not in texts:
        return "no such passage was found"
    quote, text = _words(found["quote"]), texts[found["passage"]]
    if len(quote) < SHORTEST:
        return "the quote is too short"
    starts = range(len(text) - len(quote) + 1)
    if not any(text[at : at + len(quote)] == quote for at in starts):
        return "the passage does not say this"
    return None


def _words(text: str) -> list[str]:
    """Without what models change when they copy: case, spaces, and marks around a word."""
    straight = text.casefold().replace("’", "'").replace("‘", "'")
    words = (word.strip("\"'“”„«».,;:!?()[]*_-–—…") for word in straight.split())
    return [word for word in words if word]
