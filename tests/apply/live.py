"""Real agents in Docker, each with a name, a database and a port of its own."""

import re
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg import sql
from typer.testing import CliRunner, Result

from forge.cli import app
from runtime.signin import ClientSignIn
from tests.agents.test_through_the_bank import cases as bank_cases
from tests.conftest import DATABASE_URL
from tests.plan.build import AGENT

NAME = "upgrade-test"
TOKEN_URL = "http://127.0.0.1:58090/realms/agents/protocol/openid-connect/token"


def forge(*arguments: object, **options: Any) -> Result:
    return CliRunner().invoke(app, [str(argument) for argument in arguments], **options)


class Demo:
    """An agent with a project, a database and a port of its own."""

    def __init__(self, folder: Path, plans: Path, name: str, port: int) -> None:
        self.name = name
        self.environment = {
            "AGENT_PROJECT": name,
            "AGENT_PORT": str(port),
            "AGENT_DATABASE_URL": f"postgresql://postgres:postgres@postgres:5432/live_{port}",
        }
        # The tests may run at the same time and share one bank, so each has its own alert.
        self.alert = "alert-1"
        self.spec = folder / "agent.yaml"
        self.plan_file = plans / "plan.json"
        self.url = f"http://127.0.0.1:{port}"
        self.bank, self.analyst = Caller(self.url, "bank"), Caller(self.url, "analyst")

    def edit(self, old: str, new: str, file: str = "agent.yaml") -> None:
        path = self.spec.parent / file
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.write_text(text.replace(old, new), encoding="utf-8")

    def plan(self, *options: str) -> Result:
        found = ("--url", self.url, "--out", self.plan_file)
        return forge("plan", self.spec, *found, *options, env=self.environment)

    def release(self) -> None:
        for command in ("generate", "lock"):
            done = forge(command, self.spec)
            assert done.exit_code == 0, done.output

    def apply(self, *options: str) -> Result:
        return forge("apply", self.plan_file, *options, env=self.environment)

    def containers(self) -> list[str]:
        return docker("ps", "-aq", f"--filter=label=agent.name={self.name}").split()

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

    def __init__(self, url: str, name: str, token_url: str = TOKEN_URL) -> None:
        self._sign_in = ClientSignIn(token_url, name, f"local-{name}")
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


def free_port() -> int:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        return int(free.getsockname()[1])


@contextmanager
def cleaned_up(demo: Demo) -> Iterator[Demo]:
    database = sql.Identifier(demo.environment["AGENT_DATABASE_URL"].rsplit("/", 1)[1])
    with psycopg.connect(DATABASE_URL, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(database))
        try:
            yield demo
        finally:
            if mine := demo.containers():
                docker("rm", "--force", *mine)
            images = docker("images", "--quiet", f"agent-factory/{demo.name}").split()
            if images:
                docker("rmi", "--force", *set(images))
            db.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(database))


@pytest.fixture(scope="session")
def sanctions(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Demo]:
    """The sanctions agent as it is committed, at an address of its own."""
    port = free_port()
    folder = AGENT.parent / "sanctions-check"
    demo = Demo(folder, tmp_path_factory.mktemp("sanctions"), f"sanctions-test-{port}", port)
    with cleaned_up(demo):
        demo.plan()
        first = demo.apply()
        assert first.exit_code == 0, first.output
        yield demo


@pytest.fixture
def demo(tmp_path: Path, sanctions: Demo) -> Iterator[Demo]:
    """A copy of the fraud agent, which asks the sanctions agent."""
    folder = tmp_path / "agent"
    ignored = shutil.ignore_patterns("fraud_triage", "releases", "sdk")
    shutil.copytree(AGENT, folder, ignore=ignored)
    port = free_port()
    # Its own images too, so that two tests can run at the same time.
    name = f"{NAME}-{port}"
    package = folder / name.replace("-", "_")
    shutil.copytree(AGENT / "fraud_triage" / "extensions", package / "extensions")
    demo = Demo(folder, folder, name, port)
    # Whether the context store runs or not, these tests do without it.
    demo.environment["CONTEXT_STORE_URL"] = "http://127.0.0.1:1"
    demo.environment["SANCTIONS_CHECK_URL"] = f"http://{sanctions.name}:8000"
    text = re.sub(r"(?m)^version: .*", "version: 1.0.0", demo.spec.read_text())
    demo.spec.write_text(
        text.replace("name: fraud-triage", f"name: {name}").replace("600/", "6000/")
    )
    with cleaned_up(demo):
        yield demo
