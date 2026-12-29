"""Decides whether a customer is on the list.

Same words in any order: a match. Anything close to that: possible, so that a person looks at it.
Clear only if nothing is close.
"""

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any

# How alike two names have to be, from 0 to 1.
CLOSE = 0.8


def compare(known: dict[str, Any]) -> dict[str, str]:
    name = _words(str(known["customer"].get("name") or ""))
    if not name:
        # Nobody can be cleared without a name.
        return {"sanctions": "possible"}
    result = "clear"
    for entry in known["entries"]:
        for listed in map(_words, [entry["name"], *entry["also_known_as"]]):
            if name == listed:
                return {"sanctions": "match"}
            if _is_close(name, listed):
                result = "possible"
    return {"sanctions": result}


def _words(name: str) -> list[str]:
    """Without case, accents, order and punctuation."""
    plain = unicodedata.normalize("NFKD", name.casefold())
    bare = "".join(letter for letter in plain if not unicodedata.combining(letter))
    return sorted(re.findall(r"\w+", bare))


def _is_close(name: list[str], listed: list[str]) -> bool:
    shorter, longer = sorted((set(name), set(listed)), key=len)
    # A middle name more or less.
    if len(shorter) > 1 and shorter <= longer:
        return True
    return SequenceMatcher(None, " ".join(name), " ".join(listed)).ratio() >= CLOSE
