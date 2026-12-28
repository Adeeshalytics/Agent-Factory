"""Twelve cases wait for an analyst while the agent is upgraded, in Docker, with the real bank."""

import os
import re
import shutil
import socket
import subprocess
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
    def __init__(self, folder: Path, port: int) -> None:
        self.spec = folder / "agent.yaml"
        self.plan_file = folder / "plan.json"
        self.url = f"http://127.0.0.1:{port}"
        self.http = httpx.Client(base_url=self.url, timeout=60)

    def edit(self, old: str, new: str, file: str = "agent.yaml") -> None:
        path = self.spec.parent / file
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.write_text(text.replace(old, new), encoding="utf-8")

    def plan(self) -> Result:
        return forge("plan", self.spec, "--url", self.url, "--out", self.plan_file)

    def release(self) -> None:
        for command in ("generate", "lock"):
            done = forge(command, self.spec)
            assert done.exit_code == 0, done.output

    def apply(self, *options: str) -> Result:
        return forge("apply", self.plan_file, *options)

    def start(self, _: int = 0) -> str:
        started = self.http.post("/v1/cases", json={"alert_id": "alert-1"})
        assert started.json()["status"] == "paused", started.text
        return str(started.json()["id"])

    def answer(self, case: str, answer: str) -> Any:
        return self.http.post(f"/v1/cases/{case}/decision", json={"answer": answer}).json()


def docker(*arguments: str) -> str:
    done = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=120)
    return done.stdout


@pytest.fixture
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Demo]:
    """A copy of the demo agent with a name, a database and a port of its own."""
    folder = tmp_path / "agent"
    shutil.copytree(AGENT, folder, ignore=shutil.ignore_patterns("fraud_triage", "releases"))
    code = Path("fraud_triage") / "extensions"
    shutil.copytree(AGENT / code, folder / NAME.replace("-", "_") / "extensions")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    database = f"upgrade_{port}"
    monkeypatch.setenv("AGENT_PROJECT", f"{NAME}-{port}")
    monkeypatch.setenv("AGENT_PORT", str(port))
    monkeypatch.setenv(
        "AGENT_DATABASE_URL", f"postgresql://postgres:postgres@postgres:5432/{database}"
    )
    with psycopg.connect(DATABASE_URL, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        demo = Demo(folder, port)
        text = re.sub(r"(?m)^version: .*", "version: 1.0.0", demo.spec.read_text())
        demo.spec.write_text(text.replace("name: fraud-triage", f"name: {NAME}"))
        try:
            yield demo
        finally:
            os.environ["AGENT_IMAGE"] = "none"
            docker("compose", "-f", str(folder / "compose.yaml"), "down", "--timeout=5")
            del os.environ["AGENT_IMAGE"]
            images = docker("images", "--quiet", f"agent-factory/{NAME}").split()
            if images:
                docker("rmi", "--force", *set(images))
            drop = sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database))
            db.execute(drop)


def test_twelve_paused_cases_survive_an_upgrade(demo: Demo) -> None:
    # The first release
    demo.release()
    assert "is the first release" in demo.plan().stdout
    first = demo.apply()
    assert first.exit_code == 0, first.output
    with ThreadPoolExecutor(6) as many:
        waiting = list(many.map(demo.start, range(12)))
    opened_before = len(bank_cases())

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
    assert demo.plan().exit_code == 3
    assert demo.apply().exit_code == 3
    failed = demo.apply("--accept-warnings")
    assert failed.exit_code == 1, failed.output
    assert 'tool "get_customer" is not the one this release was built for' in failed.stderr
    assert f"{NAME} 1.0.0 is open again" in failed.stdout
    assert demo.answer(waiting[0], "escalate")["status"] == "finished"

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
    assert len(bank_cases()) == opened_before + 8
