"""Whether the real models find the right passage of the bank's policy. Needs the model files:
python -m context_store.models
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from context_store.documents import EVERYONE, grant, import_folder
from context_store.models import FILES, LocalModels
from context_store.search import search
from context_store.settings import Settings
from context_store.tables import Db
from tests.test_documents import db

__all__ = ["db"]

FOLDER = Settings().models
MISSING = [name for name in FILES if not (Path(FOLDER) / name).exists()]
pytestmark = pytest.mark.skipif(bool(MISSING), reason="the models are not downloaded")

# Hardly any of these uses the words of the passage it is about.
QUESTIONS = {
    "Bitcoin wallet top up": "payment-types/crypto-exchanges",
    "Amazon vouchers for the tax office": "payment-types/gift-cards-and-vouchers",
    "Monthly payment to the landlord": "payment-types/rent-salaries-and-bills",
    "Sent cash to a relative overseas": "payment-types/payees-abroad",
    "Money back to a different account": "payment-types/refunds",
    "The name is on a government blacklist": "sanctions/match-with-the-sanctions-list",
    "Only similar to a listed person": "sanctions/possible-match-with-the-sanctions-list",
    "The screening service is down": "sanctions/no-result-from-the-sanctions-check",
    "Payment from a phone never seen before": "alert-handling/new-devices",
    "Amount far above the average": "alert-handling/large-transfers",
    "May I ask for the PIN?": "customer-contact/what-never-to-ask-for",
    "Which phone number should I use?": "customer-contact/calling-a-customer",
    "Elderly person being coached during the call": "customer-contact/vulnerable-customers",
    "Funds in and straight out again the same day": "investigation-playbook/money-mules",
    "Somebody hijacked the online banking": "investigation-playbook/account-takeover",
}


@pytest.fixture
def policy(db: Db) -> Iterator[Db]:
    for name in import_folder(db, LocalModels(FOLDER), "p", Path("documents/fraud-policy")):
        grant(db, "p", name, EVERYONE)
    yield db


def test_the_right_passage_is_among_the_first_three(policy: Db) -> None:
    models = LocalModels(FOLDER)
    places = {}
    for question, wanted in QUESTIONS.items():
        found = [each["id"] for each in search(policy, models, "p", question, "", 5) or []]
        places[question] = found.index(wanted) + 1 if wanted in found else 0

    wrong = {question: place for question, place in places.items() if not 1 <= place <= 3}
    print(places)
    assert len(wrong) <= 1, wrong
    assert sum(place == 1 for place in places.values()) >= 10, places
