"""Workers for the tests to kill.

worker.py once <agent>              takes one case to its end, and lists the moments it passed
worker.py once <agent> <place> <n>  the same, but dies the n-th time it is at this place
worker.py serve <agent>             does jobs until it is killed
"""

import json
import logging
import os
import random
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fraud_triage.graph import build_graph
from fraud_triage.tools import McpTools

from runtime.service.approvals import Approvals
from runtime.service.cases import Asked, Cases
from runtime.service.leases import LeasedSaver
from runtime.service.store import Pool, open_pool
from runtime.tools import McpServer
from tests.agents.releases import Clears, Knows, fixed_rules
from tests.agents.test_through_the_bank import BANK_TOOLS_URL
from tests.attacks.world import LOCK
from tests.conftest import DATABASE_URL

ALERT = "alert-2"
RESULTS = ("risk", "decision", "case_ref")


class Moments:
    """Every moment around a change that others can see. Ends the process at one of them.

    Each place is counted on its own. LangGraph saves in other threads, so the order of the places
    is not the same every time.
    """

    def __init__(self, place: str = "", last: int = 0) -> None:
        self._end = (place, last)
        self._lock = threading.Lock()
        self.passed: list[str] = []

    def pass_by(self, name: str) -> None:
        with self._lock:
            self.passed.append(name)
            if (name, self.passed.count(name)) == self._end:
                print(name, flush=True)
                os._exit(9)  # Nothing is closed, rolled back or said.

    @contextmanager
    def around(self, name: str) -> Iterator[None]:
        self.pass_by(f"before {name}")
        yield
        self.pass_by(f"after {name}")


class Tools(McpTools):
    def __init__(self, moments: Moments, delay: float, approvals: Approvals) -> None:
        super().__init__(
            approvals.guard(
                {
                    "bank": McpServer(BANK_TOOLS_URL),
                    "sanctions-check": Clears(),
                    "context-store": Knows(),
                }
            )
        )
        self._moments = moments
        self._delay = delay

    def _slowly(self, name: str, call: Any, given: dict[str, Any]) -> Any:
        time.sleep(random.uniform(0, self._delay))
        with self._moments.around(name):
            result = call(**given)
        time.sleep(random.uniform(0, self._delay))
        return result

    def get_customer(self, **given: Any) -> Any:
        return self._slowly("get_customer", super().get_customer, given)

    def get_transactions(self, **given: Any) -> Any:
        return self._slowly("get_transactions", super().get_transactions, given)

    def ask_sanctions_check(self, **given: Any) -> Any:
        return self._slowly("ask_sanctions_check", super().ask_sanctions_check, given)

    def read_context(self, **given: Any) -> Any:
        return self._slowly("read_context", super().read_context, given)

    def search_documents(self, **given: Any) -> Any:
        return self._slowly("search_documents", super().search_documents, given)

    def open_case(self, **given: Any) -> Any:
        return self._slowly("open_case", super().open_case, given)


class Checked(Approvals):
    moments: Moments

    def check(self, *given: Any) -> None:
        with self.moments.around("checking the write"):
            super().check(*given)


class Saver(LeasedSaver):
    def __init__(self, pool: Pool, moments: Moments) -> None:
        super().__init__(pool)
        self._moments = moments

    def put(self, *given: Any, **named: Any) -> Any:
        with self._moments.around("saving a checkpoint"):
            return super().put(*given, **named)

    def put_writes(self, *given: Any, **named: Any) -> None:
        with self._moments.around("saving a result"):
            super().put_writes(*given, **named)


class Watched(Cases):
    moments: Moments

    def _run(self, job: Any) -> str | None:
        with self.moments.around("the job"):
            return super()._run(job)

    def _tell(self, *given: Any) -> None:
        with self.moments.around("the last change, not committed"):
            super()._tell(*given)

    def _settle(self, *given: Any) -> None:
        with self.moments.around("the last change"):
            super()._settle(*given)


def build(agent: str, lease: float, moments: Moments | None = None, delay: float = 0) -> Watched:
    moments = moments or Moments()
    pool = open_pool(DATABASE_URL)
    approvals = Checked(pool, agent, "1.0.0", LOCK["spec"])
    approvals.moments = moments
    tools = Tools(moments, delay, approvals)
    graph = build_graph(tools, fixed_rules, Saver(pool, moments))
    cases = Watched(pool, graph, agent, "1.0.0", None, RESULTS, lease)
    cases.moments = moments
    cases.prepare()
    cases.open()
    return cases


def take_to_the_end(cases: Cases) -> dict[str, Any]:
    """What a caller and a worker do. Both can begin again after a crash."""
    asked = Asked("bank", "start", "start")
    case = cases.start({"alert_id": ALERT}, "gather_context", asked)["id"]
    work_through(cases, case)
    if cases.get(case)["status"] == "paused":
        cases.answer(case, "escalate", Asked("bank", "answer", "answer"))
        work_through(cases, case)
    return cases.get(case)


def work_through(cases: Cases, case: str) -> None:
    end = time.monotonic() + 30
    while cases.get(case)["status"] == "running":
        assert time.monotonic() < end, "nobody goes on with the case"
        if not cases.work():
            time.sleep(0.05)


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    if sys.argv[1] == "once":
        place, last = (sys.argv[3], int(sys.argv[4])) if len(sys.argv) > 3 else ("", 0)
        moments = Moments(place, last)
        done = take_to_the_end(build(sys.argv[2], 0.5, moments))
        print(json.dumps({"status": done["status"], "passed": moments.passed}))
    else:
        cases = build(sys.argv[2], 2, delay=0.15)
        never = threading.Event()
        for _ in range(4):
            threading.Thread(target=cases.work_until, args=[never]).start()
        cases.renew_until(never)
