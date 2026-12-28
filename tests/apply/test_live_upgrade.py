"""Twelve cases wait for an analyst while the agent is upgraded, in Docker, with the real bank."""

import re
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from psycopg import sql
from typer.testing import CliRunner, Result

from forge.cli import app
from tests.agents.test_through_the_bank import cases as bank_cases
from tests.conftest import DATABASE_URL
from tests.plan.build import AGENT

NAME = "upgrade-test"


def forge(*arguments: object) -> Result:
    return CliRunner().invoke(app, [str(argument) for argument in arguments])


class Demo:
    def __init__(self, folder: Path, name: str, port: int) -> None:
        self.name = name
        # The tests may run at the same time and share one bank, so each has its own alert.
        self.alert = "alert-1"
        self.spec = folder / "agent.yaml"
        self.plan_file = folder / "plan.json"
        self.url = f"http://127.0.0.1:{port}"
        self.http = httpx.Client(base_url=self.url, timeout=60)

    def edit(self, old: str, new: str, file: str = "agent.yaml") -> None:
        path = self.spec.parent / file
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.write_text(text.replace(old, new), encoding="utf-8")

    def plan(self, *options: str) -> Result:
        return forge("plan", self.spec, "--url", self.url, "--out", self.plan_file, *options)

    def release(self) -> None:
        for command in ("generate", "lock"):
            done = forge(command, self.spec)
            assert done.exit_code == 0, done.output

    def apply(self, *options: str) -> Result:
        return forge("apply", self.plan_file, *options)

    def start(self, _: object = None) -> str:
        started = self.http.post("/v1/cases", json={"alert_id": self.alert})
        assert started.json()["status"] == "paused", started.text
        return str(started.json()["id"])

    def answer(self, case: str, answer: str) -> Any:
        return self.http.post(f"/v1/cases/{case}/decision", json={"answer": answer}).json()


def bank_count(demo: Demo) -> int:
    return sum(case["alertId"] == demo.alert for case in bank_cases())


def docker(*arguments: str) -> str:
    done = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=120)
    return done.stdout


@pytest.fixture
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Demo]:
    """A copy of the demo agent with a name, a database and a port of its own."""
    folder = tmp_path / "agent"
    shutil.copytree(AGENT, folder, ignore=shutil.ignore_patterns("fraud_triage", "releases"))
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    database = f"upgrade_{port}"
    package = folder / f"{NAME}-{port}".replace("-", "_")
    shutil.copytree(AGENT / "fraud_triage" / "extensions", package / "extensions")
    # Its own images too, so that two tests can run at the same time.
    name = f"{NAME}-{port}"
    monkeypatch.setenv("AGENT_PROJECT", name)
    monkeypatch.setenv("AGENT_PORT", str(port))
    monkeypatch.setenv(
        "AGENT_DATABASE_URL", f"postgresql://postgres:postgres@postgres:5432/{database}"
    )
    with psycopg.connect(DATABASE_URL, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        demo = Demo(folder, name, port)
        text = re.sub(r"(?m)^version: .*", "version: 1.0.0", demo.spec.read_text())
        demo.spec.write_text(text.replace("name: fraud-triage", f"name: {name}"))
        try:
            yield demo
        finally:
            mine = docker("ps", "-aq", f"--filter=label=agent.name={name}").split()
            if mine:
                docker("rm", "--force", *mine)
            images = docker("images", "--quiet", f"agent-factory/{name}").split()
            if images:
                docker("rmi", "--force", *set(images))
            drop = sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database))
            db.execute(drop)


def test_twelve_paused_cases_survive_an_upgrade(demo: Demo) -> None:
    demo.alert = "alert-3"
    # The first release
    demo.release()
    assert "is the first release" in demo.plan().stdout
    first = demo.apply()
    assert first.exit_code == 0, first.output
    with ThreadPoolExecutor(6) as many:
        waiting = list(many.map(demo.start, range(12)))
    opened_before = bank_count(demo)

    # A rename that nobody declared
    demo.edit("analyst_check", "human_review")
    demo.edit("version: 1.0.0", "version: 2.0.0")
    bad = demo.plan()
    assert bad.exit_code == 2
    assert "12 of 12 paused cases wait there and cannot resume" in bad.stdout

    # Declared, but built for a tool that the server does not offer: found by the smoke test
    demo.edit("\nguardrails", "\nmoves: [{from: analyst_check, to: human_review}]\n\nguardrails")
    demo.edit("The customer an alert is about.", "Another tool.", "tools/bank.json")
    demo.release()
    tested = demo.plan()
    assert "SAFE       200 of 200 scenario runs pass (was 200)" in tested.stdout, tested.output
    assert tested.exit_code == 0
    failed = demo.apply()
    assert failed.exit_code == 1, failed.output
    assert 'tool "get_customer" is not the one this release was built for' in failed.stderr
    assert "closing" not in failed.stdout
    assert demo.answer(waiting[0], "escalate")["status"] == "finished"

    # A worse prompt, next to the release that is running
    prompt = demo.spec.parent / "prompts" / "assess.md"
    good_prompt = prompt.read_text(encoding="utf-8")
    prompt.write_text("Rate the fraud risk of this alert.", encoding="utf-8")
    worse = demo.plan()
    assert worse.exit_code == 2, worse.output
    assert 'BLOCKED    prompt changed in "assess"' in worse.stdout
    prompt.write_text(good_prompt, encoding="utf-8")

    # The good upgrade
    demo.edit("Another tool.", "The customer an alert is about.", "tools/bank.json")
    demo.edit("version: 2.0.0", "version: 2.0.1")
    demo.release()
    good = demo.plan()
    assert good.exit_code == 0, good.output
    assert 'Waiting cases: 11 at "analyst_check"' in good.stdout
    done = demo.apply()
    assert done.exit_code == 0, done.output

    late = demo.start()
    assert demo.http.get(f"/v1/cases/{late}").json()["step"] == "human_review"
    answers = ["escalate"] * 7 + ["clear"] * 4
    with ThreadPoolExecutor(6) as many:
        finished = list(many.map(demo.answer, waiting[1:], answers))
    assert {(case["status"], case["release"]) for case in finished} == {("finished", "2.0.1")}
    assert bank_count(demo) == opened_before + 8

    # An answer that somebody disagrees with becomes a scenario.
    asked = [str(demo.spec), waiting[1], "--url", demo.url, "--name", "lunch-was-fraud"]
    added = CliRunner().invoke(app, ["add-scenario", *asked], input="high\n\ny\ny\n")
    assert added.exit_code == 0, added.output
    assert "it fails now: risk is low, not high" in added.stdout
    written = (demo.spec.parent / "scenarios" / "lunch-was-fraud.yaml").read_text()
    assert "Lunch" not in written
    assert "amount: 12.5" in written


def test_a_change_that_cannot_be_declared_runs_beside_the_old_release(demo: Demo) -> None:
    demo.release()
    demo.plan()
    first = demo.apply()
    assert first.exit_code == 0, first.output
    with ThreadPoolExecutor(6) as many:
        waiting = list(many.map(demo.start, range(6)))
    opened_before = bank_count(demo)

    # Every waiting case holds a risk that the new release refuses to read.
    demo.edit("[low, medium, high]", "[low, high]")
    extension = next(demo.spec.parent.glob("*/extensions/fake_model.py"))
    demo.edit('"medium"', '"high"', str(extension.relative_to(demo.spec.parent)))
    demo.edit("version: 1.0.0", "version: 2.0.0")
    blocked = demo.plan()
    assert blocked.exit_code == 2
    assert 'state field "risk" no longer allows medium' in blocked.stdout
    assert "add --side-by-side" in blocked.stdout

    demo.release()
    assert demo.plan("--side-by-side", "--no-scenarios").exit_code == 3
    # Callers go on all the while.
    done, late = threading.Event(), []

    def keep_calling() -> None:
        while not done.is_set():
            late.append(demo.start())

    with ThreadPoolExecutor(1) as caller:
        calling = caller.submit(keep_calling)
        try:
            switched = demo.apply("--accept-warnings")
        finally:
            done.set()
        calling.result()
    assert switched.exit_code == 0, switched.output
    late.append(demo.start())

    started_by = {case: demo.http.get(f"/v1/cases/{case}").json()["release"] for case in late}
    assert set(started_by.values()) == {"1.0.0", "2.0.0"}
    assert "1.0.0     draining" in forge("status", demo.url).stdout
    everything = [*waiting, *late]
    with ThreadPoolExecutor(6) as many:
        finished = list(many.map(demo.answer, everything, ["escalate"] * len(everything)))
    assert {case["status"] for case in finished} == {"finished"}
    owners = {case["id"]: case["release"] for case in finished}
    assert owners == {**dict.fromkeys(waiting, "1.0.0"), **started_by}
    assert bank_count(demo) == opened_before + len(everything)

    # Nobody told the old release to stop.
    end = time.monotonic() + 30
    old = (
        "ps",
        "-q",
        "--filter=label=agent.version=1.0.0",
        f"--filter=label=agent.name={demo.name}",
    )
    while docker(*old) and time.monotonic() < end:
        time.sleep(0.5)
    assert docker(*old) == ""
    assert "1.0.0" not in forge("status", demo.url).stdout
    assert demo.http.get(f"/v1/cases/{waiting[0]}").json()["status"] == "finished"
