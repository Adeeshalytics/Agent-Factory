"""Processes that really die, with the real PostgreSQL, MCP server and Spring Boot bank."""

import json
import os
import random
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from runtime.service.cases import Asked
from runtime.service.store import Pool
from tests.agents.test_through_the_bank import cases as bank_cases
from tests.crash.worker import ALERT, build, take_to_the_end
from tests.service.test_service import pool

__all__ = ["pool"]

CASES = 100


def worker(*arguments: object, **options: Any) -> subprocess.Popen[str]:
    # Not the launcher of a virtual environment, which on Windows is a process of its own.
    python = getattr(sys, "_base_executable", sys.executable)
    command = [python, "-m", "tests.crash.worker", *map(str, arguments)]
    # It has to find everything where pytest does.
    paths = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    return subprocess.Popen(command, text=True, env=paths, **options)


def references() -> list[str]:
    return [case["reference"] for case in bank_cases() if case["alertId"] == ALERT]


def once(agent: str, *moment: object) -> str:
    process = worker("once", agent, *moment, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    said, errors = process.communicate(timeout=90)
    assert said, errors
    return said.strip()


def die_and_go_on(moment: tuple[str, int]) -> dict[str, Any]:
    agent = f"crash-{uuid4()}"
    assert once(agent, *moment) == moment[0]
    # Another worker, that knows nothing but what the first one left in the database.
    other = build(agent, 0.5)
    try:
        return take_to_the_end(other)
    finally:
        other._pool.close()


def test_a_worker_can_die_at_any_moment(checkpoint_tables: None) -> None:
    before = references()
    undisturbed = json.loads(once(f"crash-{uuid4()}"))
    assert undisturbed["status"] == "finished"
    places = Counter(undisturbed["passed"])
    print(places)
    for tool in (
        "get_customer",
        "get_transactions",
        "ask_sanctions_check",
        "read_context",
        "search_documents",
        "checking the write",
        "open_case",
    ):
        assert (places[f"before {tool}"], places[f"after {tool}"]) == (1, 1)
    assert places["after saving a checkpoint"] >= 6
    assert places["after the last change, not committed"] == places["after the last change"] == 2

    moments = [(place, n + 1) for place, count in places.items() for n in range(count)]
    with ThreadPoolExecutor(4) as many:
        found = dict(zip(moments, many.map(die_and_go_on, moments), strict=True))
    for moment, case in found.items():
        assert (moment, case["status"]) == (moment, "finished")
        assert case["result"]["decision"] == "escalate"
    opened = references()[len(before) :]
    # One more for the worker that nobody disturbed.
    assert len(set(opened)) == len(opened) == len(moments) + 1
    assert {case["result"]["case_ref"] for case in found.values()} < set(opened)


class Crew:
    """Three workers for one release. A dead one is replaced."""

    def __init__(self, agent: str, folder: Path) -> None:
        self._agent = agent
        self._path = folder / "workers.log"
        self._workers = [self._hire() for _ in range(3)]
        self.kills = 0

    def _hire(self) -> subprocess.Popen[str]:
        with self._path.open("a", encoding="utf-8") as log:
            return worker("serve", self._agent, stderr=log)

    def kill(self, index: int) -> None:
        self._workers[index].kill()
        self._workers[index].wait()
        self._workers[index] = self._hire()
        self.kills += 1

    def index(self, process: int) -> int | None:
        found = [i for i, each in enumerate(self._workers) if each.pid == process]
        return found[0] if found else None

    def close(self) -> str:
        for each in self._workers:
            each.kill()
            each.wait()
        return self._path.read_text(encoding="utf-8")


@pytest.fixture
def crew(tmp_path: Path) -> Iterator[Crew]:
    crew = Crew(f"crash-{uuid4()}", tmp_path)
    try:
        yield crew
    finally:
        crew.close()


def test_100_cases_with_random_kills_have_100_outcomes(pool: Pool, crew: Crew) -> None:
    agent = crew._agent
    before = references()
    desk = build(agent, 2)
    with pool.connection() as db:
        db.execute(
            "INSERT INTO callbacks (agent, client, url, secret) VALUES (%s, 'bank', '-', '-')",
            [agent],
        )
    asked = [Asked("bank", f"start-{number}") for number in range(CASES)]
    ids = [desk.start({"alert_id": ALERT}, "gather_context", each)["id"] for each in asked]

    random.seed(9)
    answered: set[str] = set()
    began = time.monotonic()
    next_kill, end = 0, time.monotonic() + 150
    while True:
        with pool.connection() as db:
            states = db.execute("SELECT id, status FROM cases WHERE agent = %s", [agent]).fetchall()
            busy = db.execute(
                "SELECT owner, attempts FROM jobs WHERE agent = %s AND owner IS NOT NULL"
                " AND lease_until > now()",
                [agent],
            ).fetchall()
        for case in states:
            if case["status"] == "paused" and case["id"] not in answered:
                desk.answer(case["id"], "escalate", Asked("bank", f"answer-{case['id']}"))
                answered.add(case["id"])
        if all(case["status"] == "finished" for case in states):
            break
        assert time.monotonic() < end, Counter(case["status"] for case in states)
        # Only a worker that is in the middle of something is worth killing.
        at_work = {crew.index(int(job["owner"].split(":")[1])) for job in busy} - {None}
        # By progress and not by time, so that a fast computer sees as many kills as a slow one.
        progress = sum({"paused": 1, "finished": 2}.get(case["status"], 0) for case in states)
        if at_work and progress >= next_kill:
            victim = random.choice(sorted(index for index in at_work if index is not None))
            crew.kill(victim)
            next_kill = progress + 10
        time.sleep(0.05)

    said = crew.close()
    taken_over = said.count("was left behind")
    print(f"{crew.kills} kills, {taken_over} jobs taken over, {time.monotonic() - began:.0f} s")
    assert crew.kills >= 10
    assert taken_over >= 10
    opened = references()[len(before) :]
    assert len(opened) == len(set(opened)) == CASES
    assert sorted(opened) == sorted(desk.get(case)["result"]["case_ref"] for case in ids)
    with pool.connection() as db:
        told = db.execute(
            "SELECT event->>'type' AS type, count(*) AS n, count(DISTINCT event->>'case') AS cases"
            " FROM callback_outbox WHERE agent = %s GROUP BY 1 ORDER BY 1",
            [agent],
        ).fetchall()
    assert [tuple(each.values()) for each in told] == [
        ("case.finished", CASES, CASES),
        ("case.paused", CASES, CASES),
    ]
