"""Two agents finish a case together, and one of them does so safely when the other is off."""

import time

import httpx

from runtime.signin import ClientSignIn
from tests.apply.live import TOKEN_URL, Demo, bank_count, demo, docker, sanctions

__all__ = ["demo", "sanctions"]


def test_together_and_with_one_switched_off(demo: Demo, sanctions: Demo) -> None:
    demo.alert = "alert-4"  # Harmless, but the customer is on the list.
    demo.release()
    demo.plan()
    first = demo.apply()
    assert first.exit_code == 0, first.output
    assert 'note: the agent "sanctions-check"' not in first.stdout
    opened_before = bank_count(demo)

    together = demo.start()
    asked = demo.analyst.get(f"/v1/cases/{together}").json()["question"]
    del asked["context"]
    assert asked == {"alert_id": "alert-4", "risk": "high", "sanctions": "match", "missing": []}
    done = demo.answer(together, "escalate")
    assert (done["status"], done["result"]["sanctions"]) == ("finished", "match")

    # A token for one agent is worth nothing at the other.
    token = ClientSignIn(TOKEN_URL, "bank", "local-bank").token()
    refused = httpx.post(
        f"{sanctions.url}/v1/cases",
        json={"customer": {"name": "Ada"}},
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "k"},
    )
    assert (refused.status_code, refused.json()["code"]) == (401, "token_invalid")

    other = sanctions.containers()
    assert len(other) == 3
    docker("stop", "--time=5", *other)
    try:
        began = time.monotonic()
        alone = demo.start()
        assert time.monotonic() - began < 45
        asked = demo.analyst.get(f"/v1/cases/{alone}").json()["question"]
        del asked["context"]
        assert asked == {
            "alert_id": "alert-4",
            "risk": "medium",
            "sanctions": None,
            "missing": ["sanctions-check"],
        }
        done = demo.answer(alone, "escalate")
        assert (done["status"], done["result"]["sanctions"]) == ("finished", None)
        assert bank_count(demo) == opened_before + 2
        # An upgrade is still possible, and says what is missing.
        again = demo.apply()
        assert again.exit_code == 0, again.output
        assert 'note: the agent "sanctions-check" does not answer' in again.stdout
    finally:
        docker("start", *other)

    end = time.monotonic() + 60
    while time.monotonic() < end:
        back = demo.analyst.get(f"/v1/cases/{demo.start()}").json()["question"]
        if not back["missing"]:
            break
    assert (back["sanctions"], back["missing"]) == ("match", [])
