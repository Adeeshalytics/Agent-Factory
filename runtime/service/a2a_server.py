"""Lets other agents start and follow cases over A2A 1.0. A task is a case.

A question that a case waits at is for a person, so no message answers it. An agent that takes part
in a conversation could otherwise approve something by accident.
"""

import asyncio
import time
from collections.abc import AsyncGenerator
from typing import Any, NoReturn
from uuid import uuid4

from a2a.helpers.proto_helpers import get_data_parts, new_data_artifact, new_data_message
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.request_handler import RequestHandler, validate_request_params
from a2a.server.routes.common import ServerCallContextBuilder
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    GetTaskRequest,
    SendMessageRequest,
    Task,
    TaskState,
    TaskStatus,
)
from a2a.utils.errors import (
    A2AError,
    ContentTypeNotSupportedError,
    InternalError,
    InvalidParamsError,
    InvalidRequestError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from fastapi import Request
from starlette.concurrency import run_in_threadpool

from runtime.cards import plain
from runtime.service.front import Front
from runtime.service.problems import Refused
from runtime.service.signin import Caller

STATES = {
    "running": TaskState.TASK_STATE_WORKING,
    "paused": TaskState.TASK_STATE_INPUT_REQUIRED,
    "failed": TaskState.TASK_STATE_FAILED,
    "finished": TaskState.TASK_STATE_COMPLETED,
    "cancelled": TaskState.TASK_STATE_CANCELED,
}
JSON = "application/json"
# How long a caller that wants to wait gets to do so. After that it has to ask again.
PATIENCE = 60


def dispatcher(front: Front) -> JsonRpcDispatcher:
    return JsonRpcDispatcher(Tasks(front), _Context())


class _Context(ServerCallContextBuilder):
    def build(self, request: Request) -> ServerCallContext:
        # The router has checked who this is.
        state = {"headers": dict(request.headers), "caller": request.state.caller}
        return ServerCallContext(state=state)


class Tasks(RequestHandler):
    def __init__(self, front: Front) -> None:
        self._front = front

    @validate_request_params
    async def on_message_send(self, params: SendMessageRequest, context: ServerCallContext) -> Task:
        message = params.message
        if message.task_id:
            raise UnsupportedOperationError("a person has to answer, with a request to /v1/cases")
        if not 0 < len(message.message_id) <= 255:
            raise InvalidParamsError("a message id has 1 to 255 characters")
        given = get_data_parts(message.parts)
        if len(given) != 1 or len(message.parts) != 1 or not isinstance(given[0], dict):
            raise ContentTypeNotSupportedError("send one data part with the values of the case")
        caller = _caller(context)
        case = await _do(self._front.start, caller, plain(given[0]), message.message_id)
        end = time.monotonic() + PATIENCE
        pause = 0.1
        while (
            case["status"] == "running"
            and not params.configuration.return_immediately
            and time.monotonic() < end
        ):
            await asyncio.sleep(pause)
            pause = min(2 * pause, 2)
            case = await _do(self._front.get, caller, case["id"])
        return _task(case)

    async def on_get_task(self, params: GetTaskRequest, context: ServerCallContext) -> Task:
        return _task(await _do(self._front.get, _caller(context), params.id))

    async def on_cancel_task(self, params: CancelTaskRequest, context: ServerCallContext) -> Task:
        try:
            case = await _do(self._front.act, _caller(context), params.id, "cancel", uuid4().hex)
        except InvalidRequestError as error:
            raise TaskNotCancelableError(error.message) from error
        return _task(case)

    # The card says that there is none of this.

    async def on_message_send_stream(
        self, params: Any, context: ServerCallContext
    ) -> AsyncGenerator[Any]:
        _unsupported()
        yield

    async def on_subscribe_to_task(
        self, params: Any, context: ServerCallContext
    ) -> AsyncGenerator[Any]:
        _unsupported()
        yield

    async def on_list_tasks(self, params: Any, context: ServerCallContext) -> Any:
        _unsupported()

    async def on_create_task_push_notification_config(
        self, params: Any, context: ServerCallContext
    ) -> Any:
        _unsupported()

    async def on_get_task_push_notification_config(
        self, params: Any, context: ServerCallContext
    ) -> Any:
        _unsupported()

    async def on_list_task_push_notification_configs(
        self, params: Any, context: ServerCallContext
    ) -> Any:
        _unsupported()

    async def on_delete_task_push_notification_config(
        self, params: Any, context: ServerCallContext
    ) -> None:
        _unsupported()

    async def on_get_extended_agent_card(self, params: Any, context: ServerCallContext) -> Any:
        _unsupported()


def _unsupported() -> NoReturn:
    raise UnsupportedOperationError


def _caller(context: ServerCallContext) -> Caller:
    caller = context.state["caller"]
    assert isinstance(caller, Caller)
    return caller


async def _do(work: Any, *given: Any) -> dict[str, Any]:
    try:
        found: dict[str, Any] = await run_in_threadpool(work, *given)
        return found
    except Refused as error:
        kinds: dict[int, type[A2AError]] = {404: TaskNotFoundError, 422: InvalidParamsError}
        kind = kinds.get(
            error.status, InternalError if error.status >= 500 else InvalidRequestError
        )
        raise kind(str(error), {"status": error.status, "code": error.code}) from None


def _task(case: dict[str, Any]) -> Task:
    name = case["id"]
    status = TaskStatus(state=STATES[case["status"]])
    said = {key: case[key] for key in ("question", "reason") if case.get(key) is not None}
    if said:
        status.message.CopyFrom(new_data_message(said, JSON, context_id=name, task_id=name))
    task = Task(id=name, context_id=name, status=status)
    if case["status"] == "finished":
        result = case.get("result") or {}
        task.artifacts.append(new_data_artifact("result", result, JSON, artifact_id="result"))
    return task
