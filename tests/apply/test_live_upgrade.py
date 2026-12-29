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
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg import sql
from typer.testing import CliRunner, Result

from forge.apply.signin import ClientSignIn
from forge.cli import app
from tests.agents.test_through_the_bank import BANK_URL
from tests.agents.test_through_the_bank import cases as bank_cases
from tests.conftest import DATABASE_URL
from tests.plan.build import AGENT

NAME = "upgrade-test"
TOKEN_URL = "http://127.0.0.1:58090/realms/agents/protocol/openid-connect/token"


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
        self.bank, self.analyst = Caller(self.url, "bank"), Caller(self.url, "analyst")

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
        started = self.bank.post("/v1/cases", {"alert_id": self.alert})
        assert started.status_code == 202, started.text
        case = str(started.json()["id"])
        assert self.settled(case)["status"] == "paused"
        return case

    def answer(self, case: str, answer: str) -> Any:
        accepted = self.analyst.post(f"/v1/cases/{case}/decision", {"answer": answer})
        assert accepted.status_code == 202, accepted.text
        return self.settled(case)

    def settled(self, case: str) -> Any:
        """The case once its job is done."""
        # Long enough for the lease of a dead worker to run out.
        end = time.monotonic() + 90
        while time.monotonic() < end:
            found = self.analyst.get(f"/v1/cases/{case}").json()
            if found["status"] != "running":
                return found
            time.sleep(0.1)
        raise AssertionError(f"case {case} is still running")


class Caller:
    """A client that signs in at the real Keycloak."""

    def __init__(self, url: str, name: str) -> None:
        self._sign_in = ClientSignIn(TOKEN_URL, name, f"local-{name}")
        self._http = httpx.Client(base_url=url, timeout=60)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._sign_in.token()}"}

    def get(self, path: str) -> httpx.Response:
        while True:
            answer = self._http.get(path, headers=self._headers())
            if answer.status_code != 502:
                return answer
            time.sleep(0.2)

    def post(self, path: str, body: Any = None, key: str | None = None) -> httpx.Response:
        headers = {**self._headers(), "Idempotency-Key": key or uuid4().hex}
        while True:
            answer = self._http.post(path, json=body, headers=headers)
            # The container died with the request. With the same key, asking again is safe.
            if answer.status_code != 502:
                return answer
            time.sleep(0.2)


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
        demo.spec.write_text(
            text.replace("name: fraud-triage", f"name: {name}").replace("600/", "6000/")
        )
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


def check_the_doors(demo: Demo) -> None:
    """Sign-in, repeated requests, cancelling and callbacks, with nothing played by the test."""
    assert httpx.post(f"{demo.url}/v1/cases", json={"alert_id": demo.alert}).status_code == 401
    refused = demo.analyst.post("/v1/cases", {"alert_id": demo.alert})
    assert (refused.status_code, refused.json()["code"]) == (403, "scope_missing")
    assert demo.bank.get("/admin/cases").status_code == 403

    admin = {"Authorization": f"Bearer {ClientSignIn(TOKEN_URL, 'forge', 'local-forge').token()}"}
    address = {
        "url": "http://mock-bank:8080/callbacks",
        "secret": "local-callback-secret-0123456789",
    }
    registered = httpx.put(f"{demo.url}/admin/callbacks/bank", json=address, headers=admin)
    assert registered.status_code == 204, registered.text

    first, again = (demo.bank.post("/v1/cases", {"alert_id": demo.alert}, "k-1") for _ in "ab")
    assert (first.status_code, first.text) == (202, again.text)
    case = first.json()["id"]
    assert demo.settled(case)["status"] == "paused"
    assert demo.bank.post(f"/v1/cases/{case}/cancel").json()["status"] == "cancelled"

    end = time.monotonic() + 20
    heard: list[str] = []
    while len(heard) < 2 and time.monotonic() < end:
        time.sleep(0.2)
        events = httpx.get(f"{BANK_URL}/callbacks").json()
        heard = [event["type"] for event in events if event["case"] == case]
    assert heard == ["case.paused", "case.cancelled"]
    forged = {"Agent-Signature": f"t={int(time.time())},v1={'0' * 64}"}
    body = {"id": "x", "case": case, "type": "case.finished"}
    assert httpx.post(f"{BANK_URL}/callbacks", json=body, headers=forged).status_code == 401


def test_twelve_paused_cases_survive_an_upgrade(demo: Demo) -> None:
    demo.alert = "alert-3"
    # The first release
    demo.release()
    assert "is the first release" in demo.plan().stdout
    first = demo.apply()
    assert first.exit_code == 0, first.output
    check_the_doors(demo)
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
    assert demo.analyst.get(f"/v1/cases/{late}").json()["step"] == "human_review"
    answers = ["escalate"] * 7 + ["clear"] * 4
    named = (f"--filter=label=agent.name={demo.name}", "--filter=label=agent.version=2.0.1")
    workers = docker("ps", "-q", *named).split()
    assert len(workers) == 2
    with ThreadPoolExecutor(6) as many:
        going_on = many.map(demo.answer, waiting[1:], answers)
        docker("kill", workers[0])
        finished = list(going_on)
    assert docker("ps", "-q", *named).split() == workers[1:]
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

    started_by = {case: demo.analyst.get(f"/v1/cases/{case}").json()["release"] for case in late}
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
    assert demo.analyst.get(f"/v1/cases/{waiting[0]}").json()["status"] == "finished"
