"""The document search with the real models, the real sign-in and a real agent.

Needs the same as test_live_context.py.
"""

from typing import Any

import httpx

from runtime.signin import ClientSignIn
from tests.apply.live import TOKEN_URL, Demo, demo, sanctions
from tests.context.test_live_context import STORE, fast, store

__all__ = ["demo", "fast", "sanctions"]

RULES = "fraud-policy/alert-handling"


def ask(client: str, question: str, reader: str) -> httpx.Response:
    token = ClientSignIn(TOKEN_URL, client, f"local-{client}").token()
    asked = {"collection": "fraud-policy", "query": question, "reader": reader}
    headers = {"Authorization": f"Bearer {token}"}
    return httpx.post(f"{STORE}/search", json=asked, headers=headers, timeout=20)


def documents(answer: httpx.Response) -> set[str]:
    return {each["document"] for each in answer.raise_for_status().json()["passages"]}


def test_revoked_access_counts_from_the_next_case_on(demo: Demo) -> None:
    demo.alert = "alert-1"
    demo.environment["CONTEXT_STORE_URL"] = "http://context-store:8000"
    demo.release()
    demo.plan()
    first = demo.apply()
    assert first.exit_code == 0, first.output
    assert "note:" not in first.stdout

    def start() -> tuple[str, Any]:
        case = demo.start()
        return case, demo.analyst.get(f"/v1/cases/{case}").json()["question"]["context"]

    def shown(known: Any) -> set[str]:
        assert "unusable" not in known["documents"], known
        return {each["id"].split("/")[0] for each in known["documents"]["passages"]}

    old, before = start()
    assert before["documents"]["reader"] == "bank"
    assert "alert-handling" in shown(before)
    texts = {each["id"]: each["text"] for each in before["documents"]["passages"]}
    assert before["citations"]["kept"] and not before["citations"]["dropped"]
    for each in before["citations"]["kept"]:
        assert each["quote"] in texts[each["passage"]]

    assert "revoke" in store("revoke", RULES, "*")
    try:
        _, after = start()
        assert shown(after) and "alert-handling" not in shown(after)
        # The earlier case still shows what its decision rested on.
        [known] = demo.analyst.get(f"/v1/cases/{old}/context").json()["snapshots"]
        assert known["documents"] == before["documents"]
        assert known["citations"] == before["citations"]
    finally:
        store("grant", RULES, "*")
    assert "alert-handling" in shown(start()[1])


def test_only_whom_a_document_is_meant_for_finds_it() -> None:
    question = "Money goes in and out of the account within a day"
    assert "investigation-playbook" in documents(ask("fraud-triage", question, "bank"))
    for reader in ("analyst", ""):
        assert "investigation-playbook" not in documents(ask("fraud-triage", question, reader))


def test_only_agents_search() -> None:
    assert httpx.post(f"{STORE}/search", json={"collection": "x", "query": ""}).status_code == 401
    # A caller of the agents cannot go past them and claim to be somebody.
    assert ask("bank", "crypto", "bank").status_code == 401
    assert "fraud-policy/investigation-playbook: bank" in store("readers")
