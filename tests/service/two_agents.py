"""The sanctions agent behind its own router, for tests that ask it something."""

import contextlib
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import httpx
import uvicorn
from fastapi.testclient import TestClient
from sanctions_check.graph import build_graph
from sanctions_check.state import FIELDS
from sanctions_check.tools import McpTools
from sanctions_list import Customer, search_list

from forge.lock.release import current
from runtime.agents import Agent
from runtime.models import FakeModel
from runtime.results import result_fields
from runtime.service.__main__ import about
from runtime.service.app import create_app
from runtime.service.cases import Cases
from runtime.service.leases import LeasedSaver
from runtime.service.store import Pool
from tests.plan.build import AGENT
from tests.service.test_side_by_side import World

URL = "http://sanctions-check"
LOCK: dict[str, Any] = {
    "hash": "sha256:2",
    **current(AGENT.parent / "sanctions-check" / "agent.yaml").model_dump(mode="json"),
}


class List:
    """The tool server, without a network. Can be out of order."""

    def __init__(self) -> None:
        self.is_up = True

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        assert tool == "search_list"
        if not self.is_up:
            raise RuntimeError("the list is not there")
        return search_list(Customer(**arguments["customer"])).model_dump()


class Release:
    """The one release of the sanctions agent."""

    def __init__(self, pool: Pool, agent: str) -> None:
        self.list = List()
        graph = build_graph(
            McpTools({"sanctions-list": self.list}), FakeModel({}), LeasedSaver(pool)
        )
        self.cases = Cases(pool, graph, agent, "1.0.0", None, result_fields(LOCK))
        self.cases.prepare()
        self.cases.open()
        app = create_app(self.cases, FIELDS, {}, LOCK, "secret", [], about=about("sanctions_check"))
        self.http = TestClient(app, headers={"Authorization": "Bearer secret"})

    def work(self) -> None:
        while self.cases.work():
            pass


class Lost(httpx.AsyncBaseTransport):
    """A network that carries the request, but loses the first answers to a new message."""

    def __init__(self, to: httpx.AsyncBaseTransport, times: int) -> None:
        self._to = to
        self._left = times

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        answer = await self._to.handle_async_request(request)
        if b"SendMessage" in request.content and self._left:
            self._left -= 1
            raise httpx.ReadError("the line dropped", request=request)
        return answer


class Sanctions:
    def __init__(self, pool: Pool) -> None:
        self.world = World(pool, f"test-{uuid4()}")
        self.release = Release(pool, self.world.agent)
        self.world.up["1.0.0"] = self.release  # type: ignore[assignment]

    def agent(self, lost: int = 0, scope: str = "cases.write", **options: Any) -> Agent:
        """The way another agent reaches it."""
        transport = Lost(httpx.ASGITransport(self.world.app), lost)
        token: Callable[[], str] = lambda: self.world.identity.token("fraud-triage", scope)  # noqa: E731
        return Agent(URL, token, transport=transport, **{"pause": 0, **options})

    def statuses(self) -> list[str]:
        return [case["status"] for case in self.all()]

    def all(self) -> list[dict[str, Any]]:
        with self.world.pool.connection() as db:
            return db.execute(
                "SELECT id, status FROM cases WHERE agent = %s", [self.world.agent]
            ).fetchall()

    def working(self) -> contextlib.AbstractContextManager[None]:
        return working(self.release)


@contextlib.contextmanager
def working(release: Any) -> Iterator[None]:
    """What the threads of a service do."""
    stop = threading.Event()

    def work() -> None:
        while not stop.wait(0.02):
            release.work()

    worker = threading.Thread(target=work)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


@contextlib.contextmanager
def served(app: Any) -> Iterator[str]:
    """At a real address, for clients that cannot do without one."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        while not server.started:
            time.sleep(0.01)
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join()
