"""The fraud agent asks the sanctions agent over A2A. Both routers are real, the network is not."""

import time
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fraud_triage.graph import build_graph
from fraud_triage.tools import AskSanctionsCheckResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from examples.handwritten.fraud_agent import FakeBank
from runtime.agents import Agent
from runtime.cards import plain
from runtime.service.app import _agent_problems
from runtime.service.store import Pool
from tests.agents.releases import BankTools, fixed_rules
from tests.service.test_service import agent, pool
from tests.service.test_side_by_side import World
from tests.service.two_agents import URL, Sanctions, working

__all__ = ["agent", "pool"]

CONFIG: Any = {"configurable": {"thread_id": "case-1"}}
LISTED = {"id": "c-4", "name": "Viktor Example"}


@pytest.fixture
def sanctions(pool: Pool) -> Sanctions:
    return Sanctions(pool)


class Tools(BankTools):
    """The bank in memory, and the other agent for real."""

    def __init__(self, other: Agent, name: str = "Viktor Example") -> None:
        super().__init__(FakeBank())
        self._other = other
        self._name = name

    def get_customer(self, *, alert_id: str) -> Any:
        return {"customer": {"id": "c-4", "name": self._name}}

    def get_transactions(self, *, alert_id: str) -> Any:
        return {"transactions": [{"amount": 20.0, "new_device": False}]}

    def ask_sanctions_check(self, **given: Any) -> AskSanctionsCheckResult:
        answer: Any = self._other.call("ask_sanctions_check", given)
        return answer  # type: ignore[no-any-return]


def ask(other: Agent, key: str | None = None, **customer: Any) -> Any:
    given = {"customer": customer or LISTED, "idempotency_key": key or uuid4().hex}
    return other.call("ask_sanctions_check", given)


def test_two_agents_finish_a_case_together(sanctions: Sanctions) -> None:
    tools = Tools(sanctions.agent())
    graph = build_graph(tools, fixed_rules, InMemorySaver())
    with sanctions.working():
        paused = graph.invoke({"alert_id": "alert-4"}, CONFIG)

    # Nothing about the transfer is unusual. It is what the other agent said that counts.
    shown = paused["__interrupt__"][0].value
    del shown["context"]
    assert shown == {
        "alert_id": "alert-4",
        "risk": "high",
        "sanctions": "match",
        "missing": [],
    }
    done = graph.invoke(Command(resume="escalate"), CONFIG)
    assert done["case_ref"]
    assert sanctions.statuses() == ["finished"]


def test_a_case_goes_on_without_the_other_agent_and_says_so(
    sanctions: Sanctions, caplog: pytest.LogCaptureFixture
) -> None:
    sanctions.world.up.clear()
    graph = build_graph(Tools(sanctions.agent(), "Ada Brown"), fixed_rules, InMemorySaver())

    paused = graph.invoke({"alert_id": "alert-4"}, CONFIG)

    shown = paused["__interrupt__"][0].value
    del shown["context"]
    assert shown == {
        "alert_id": "alert-4",
        # Low without the missing answer.
        "risk": "medium",
        "sanctions": None,
        "missing": ["sanctions-check"],
    }
    assert graph.invoke(Command(resume="escalate"), CONFIG)["case_ref"]
    assert caplog.text.count("attempt") == 3
    assert "Ada" not in caplog.text


@pytest.mark.parametrize(
    ("name", "found"),
    [("Example, VIKTOR", "match"), ("Viktor Exampel", "possible"), ("Ada Brown", "clear")],
)
def test_the_answer_of_the_other_agent_arrives(sanctions: Sanctions, name: str, found: str) -> None:
    with sanctions.working():
        assert ask(sanctions.agent(), name=name) == {"sanctions": found}


def test_asking_again_after_a_lost_answer_starts_nothing_twice(sanctions: Sanctions) -> None:
    with sanctions.working():
        assert ask(sanctions.agent(lost=2), "case-1:check_sanctions:3:1") == {"sanctions": "match"}
        # What a worker does that takes over from one that died.
        again = ask(sanctions.agent(), "case-1:check_sanctions:3:1")
    assert again == {"sanctions": "match"}
    assert sanctions.statuses() == ["finished"]


def test_an_agent_that_is_too_slow_is_not_waited_for(sanctions: Sanctions) -> None:
    began = time.monotonic()
    assert ask(sanctions.agent(timeout=1.5)) == {}
    assert time.monotonic() - began < 6
    # And it does not go on with something that nobody needs any more.
    sanctions.release.work()
    assert sanctions.statuses() == ["cancelled"]


def test_an_agent_that_fails_gives_no_answer(sanctions: Sanctions) -> None:
    sanctions.release.list.is_up = False
    with sanctions.working():
        assert ask(sanctions.agent()) == {}
    # Cancelling it would hide the failure from those who have to look into it.
    assert sanctions.statuses() == ["failed"]


def test_an_agent_that_asks_a_person_gives_no_answer(pool: Pool, agent: str) -> None:
    world = World(pool, agent)
    fraud = world.add("1.0.0")
    fraud.cases.open()
    other = Agent(
        URL,
        lambda: world.identity.token("fraud-triage", "cases.write"),
        timeout=3,
        transport=httpx.ASGITransport(world.app),
    )
    with working(fraud):
        found = other.call("ask", {"alert_id": "alert-1", "idempotency_key": "k"})

    assert found == {}
    with pool.connection() as db:
        states = db.execute("SELECT status FROM cases WHERE agent = %s", [agent]).fetchall()
    assert states == [{"status": "cancelled"}]


@pytest.mark.parametrize("scope", ["", "cases.approve"])
def test_an_agent_without_the_scope_gets_no_answer(sanctions: Sanctions, scope: str) -> None:
    assert ask(sanctions.agent(scope=scope)) == {}
    assert sanctions.statuses() == []


def test_the_token_goes_nowhere_else(sanctions: Sanctions) -> None:
    asked = []

    async def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        card = {
            "name": "sanctions-check",
            "supportedInterfaces": [
                {
                    "url": "http://somebody-else/a2a",
                    "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0",
                }
            ],
        }
        return httpx.Response(200, json=card)

    other = Agent(URL, lambda: "token", transport=httpx.MockTransport(answer), pause=0)
    assert ask(other) == {}
    assert asked == ["sanctions-check"]


def test_the_smoke_test_tells_wrong_from_away(sanctions: Sanctions) -> None:
    contract = sanctions.agent().contract()
    assert contract is not None
    lock = {"agents": {"sanctions-check": contract}}
    there = {"sanctions-check": sanctions.agent()}

    assert _agent_problems(there, lock) == ([], [])
    # Other words for the same.
    contract["description"] = "Looks at names."
    assert _agent_problems(there, lock) == ([], [])
    contract["outputSchema"] = {"type": "object"}
    problem = 'the agent "sanctions-check" is not the one this release was built for'
    assert _agent_problems(there, lock) == ([problem], [])
    assert _agent_problems({}, lock)[0] == ['no address is set for the agent "sanctions-check"']
    away = {"sanctions-check": Agent("http://127.0.0.1:1", lambda: "")}
    problems, [note] = _agent_problems(away, lock)
    assert not problems and "cases go on without it" in note


def test_whole_numbers_stay_whole() -> None:
    assert repr(plain({"a": [1.0, 2.5], "b": True, "c": None})) == (
        "{'a': [1, 2.5], 'b': True, 'c': None}"
    )
