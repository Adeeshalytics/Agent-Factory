"""Asks another agent over A2A 1.0.

It is never sure to answer, so the case that asks must not depend on it. Whatever goes wrong here
ends as an empty answer, and the case goes on without it.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from runtime.cards import contract_in, plain
from runtime.tools import KEY
from runtime.tracing import span

log = logging.getLogger(__name__)

CARD = "/.well-known/agent-card.json"


class NoAnswer(Exception):
    """The other agent will not answer this, however often it is asked."""


class Agent:
    def __init__(
        self,
        url: str,
        token: Callable[[], str],
        timeout: float = 30,
        tries: int = 3,
        pause: float = 1,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = url.rstrip("/")
        self._token = token
        # For everything together: all tries, the work of the other agent and the pauses.
        self._timeout = timeout
        self._tries = tries
        self._pause = pause
        self._transport = transport

    def contract(self) -> dict[str, Any] | None:
        """What it takes and gives back, from its card. Fails if it cannot be reached."""
        return contract_in(asyncio.run(self._card()))

    async def _card(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=5, trust_env=False, transport=self._transport) as http:
            answer = await http.get(self._url + CARD)
            found: dict[str, Any] = answer.raise_for_status().json()
            return found

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """What it found out, or nothing.

        The key is the id of the message. The same one again leads to the same task, so a case that
        is repeated after a crash does not start the work twice.
        """
        given = {n: value for n, value in arguments.items() if value is not None and n != KEY}
        with span(f"agent {name}") as current:
            try:
                return asyncio.run(self._ask(given, arguments[KEY]))
            except Exception as error:
                # The error may quote the case.
                log.warning("no answer from the agent %s: %s", name, type(error).__name__)
                current.set_attribute("agent.no_answer", True)
                return {}

    async def _ask(self, given: dict[str, Any], key: str) -> dict[str, Any]:
        # The task that still needs to be cancelled if nobody waits for it any more.
        started: list[str] = []
        try:
            async with asyncio.timeout(self._timeout):
                for attempt in range(1, self._tries + 1):
                    try:
                        return await self._once(given, key, started)
                    except NoAnswer:
                        raise
                    except Exception as error:
                        log.warning("attempt %d failed: %s", attempt, type(error).__name__)
                        if attempt == self._tries:
                            raise
                    await asyncio.sleep(self._pause * attempt)
        except Exception:
            if started:
                await self._cancel(started[-1])
            raise
        raise NoAnswer("it was not asked")

    async def _once(self, given: dict[str, Any], key: str, started: list[str]) -> dict[str, Any]:
        # Takes a second to load, and most agents ask nobody.
        from a2a.helpers.proto_helpers import get_data_parts, new_data_part
        from a2a.types.a2a_pb2 import GetTaskRequest, Message, Role, SendMessageRequest, TaskState

        async with self._http() as http:
            client = await self._connect(http)
            parts = [new_data_part(given, "application/json")]
            message = Message(message_id=key, role=Role.ROLE_USER, parts=parts)
            task = None
            async for answer in client.send_message(SendMessageRequest(message=message)):
                task = answer.task if answer.HasField("task") else None
            if task is None:
                raise NoAnswer("it did not start a task")
            started.append(task.id)
            pause = 0.1
            while task.status.state in (
                TaskState.TASK_STATE_SUBMITTED,
                TaskState.TASK_STATE_WORKING,
            ):
                await asyncio.sleep(pause)
                pause = min(2 * pause, 2)
                task = await client.get_task(GetTaskRequest(id=task.id))
            if task.status.state != TaskState.TASK_STATE_INPUT_REQUIRED:
                started.clear()  # It is over, and a failure must stay visible there.
            if task.status.state != TaskState.TASK_STATE_COMPLETED:
                # It failed, or waits for a person who does not know that somebody else waits too.
                raise NoAnswer(TaskState.Name(task.status.state))
            found = [data for each in task.artifacts for data in get_data_parts(each.parts)]
            if len(found) != 1 or not isinstance(found[0], dict):
                raise NoAnswer("the result is not one group of named values")
            result: dict[str, Any] = plain(found[0])
            return result

    async def _cancel(self, task: str) -> None:
        """Nobody waits for it any more. If this fails, it only does work for nothing."""
        from a2a.types.a2a_pb2 import CancelTaskRequest

        try:
            async with asyncio.timeout(5), self._http() as http:
                await (await self._connect(http)).cancel_task(CancelTaskRequest(id=task))
        except Exception as error:
            log.info("a task nobody waits for was not cancelled: %s", type(error).__name__)

    def _http(self) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {self._token()}"}
        return httpx.AsyncClient(
            headers=headers, timeout=10, trust_env=False, transport=self._transport
        )

    async def _connect(self, http: httpx.AsyncClient) -> Any:
        from a2a.client.card_resolver import A2ACardResolver
        from a2a.client.client import ClientConfig
        from a2a.client.client_factory import ClientFactory

        card = await A2ACardResolver(http, self._url).get_agent_card()
        for interface in card.supported_interfaces:
            # The access token goes there, so a card may not send it to somebody else.
            if urlsplit(interface.url)[:2] != urlsplit(self._url)[:2]:
                raise NoAnswer(f"its card leads away from {self._url}")
        config = ClientConfig(streaming=False, polling=True, httpx_client=http)
        return ClientFactory(config).create(card)
