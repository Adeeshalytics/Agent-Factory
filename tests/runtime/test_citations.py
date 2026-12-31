"""A claim about the bank's policy only counts with words that really are in a passage."""

from typing import Any

import pytest

from runtime.citations import checked, with_citations

PASSAGES = [
    {
        "id": "limits/large",
        "text": "Never transfer more than 1,000 to a new payee.\nCall the customer’s own number.",
    },
    {"id": "limits/small", "text": "Small payments are fine."},
]


def cite(quote: Any, passage: Any = "limits/large", claim: Any = "There is a limit") -> Any:
    return checked(PASSAGES, [{"claim": claim, "passage": passage, "quote": quote}])


@pytest.mark.parametrize(
    "quote",
    [
        "Never transfer more than 1,000 to a new payee.",
        "never transfer  more\nthan 1,000",
        '"to a new payee. Call the customer\'s own number"',
    ],
)
def test_real_words_are_kept(quote: str) -> None:
    kept = {"claim": "There is a limit", "passage": "limits/large", "quote": quote}
    assert cite(quote) == {"kept": [kept], "dropped": []}


@pytest.mark.parametrize(
    ("given", "reason"),
    [
        (cite("Never transfer more than 5,000"), "the passage does not say this"),
        # Whole words, or "never" would hold an "ever".
        (cite("ever transfer more than"), "the passage does not say this"),
        (cite("Never transfer to a new payee"), "the passage does not say this"),
        (cite("Never transfer ... a new payee"), "the passage does not say this"),
        (cite("Small payments are fine"), "the passage does not say this"),
        (cite("Never transfer more", "limits/secret"), "no such passage was found"),
        (cite("new payee"), "the quote is too short"),
        (cite(""), "the quote is too short"),
        (cite(". , ! -"), "the quote is too short"),
        (cite(None), "it is not a complete citation"),
        (cite("Never transfer more", ["limits/large"]), "it is not a complete citation"),
        (cite("Never transfer more", claim=""), "it is not a complete citation"),
        (checked(PASSAGES, ["Never transfer more"]), "it is not a complete citation"),
        (checked(PASSAGES, "all of it"), "it is not a complete citation"),
        (
            checked([], [{"claim": "a", "passage": "x", "quote": "a b c"}]),
            "no such passage was found",
        ),
    ],
)
def test_an_invented_citation_is_dropped_and_flagged(given: Any, reason: str) -> None:
    assert given["kept"] == []
    assert [each["reason"] for each in given["dropped"]] == [reason]
    # Nobody is shown what was claimed.
    assert "There is a limit" not in str(given)


def test_no_citation_is_fine() -> None:
    assert checked(PASSAGES, []) == checked(PASSAGES, None) == {"kept": [], "dropped": []}


def test_the_model_is_asked_for_citations() -> None:
    schema = {"properties": {"risk": {}}, "required": ["risk"], "additionalProperties": False}
    wanted = with_citations(schema)
    assert wanted["required"] == ["risk", "citations"]
    part = wanted["properties"]["citations"]["items"]
    assert part["required"] == ["claim", "passage", "quote"]
    assert schema["required"] == ["risk"]
