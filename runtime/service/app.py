"""The web service around one release of an agent.

Only the router may call it. The router has checked who the caller is and what it may do.
"""

import hashlib
import hmac
import json
from collections.abc import Mapping
from contextlib import suppress
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, Request
from pydantic import BaseModel, ConfigDict

from runtime.agents import Agent
from runtime.context import ContextStore, definition_hash
from runtime.models import redact
from runtime.service.cases import Asked, Cases
from runtime.service.problems import Refused, add_problems
from runtime.state import Fields, StateError
from runtime.tools import McpServer, cause


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str


class Opening(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    # The release that is replaced, if there is one.
    after: str | None = None
    # Whether to take over its waiting cases, or to leave them where they are.
    take_cases: bool = False


def admin_only(token: str) -> Any:
    def check(authorization: Annotated[str, Header()] = "") -> None:
        if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise Refused(401, "the admin token is missing or wrong")

    return Depends(check)


async def _asked(
    request: Request,
    agent_client: Annotated[str, Header()] = "",
    idempotency_key: Annotated[str | None, Header()] = None,
) -> Asked:
    body = await request.body()
    # The same values in another order or layout are the same request.
    with suppress(ValueError):
        body = json.dumps(json.loads(body), sort_keys=True).encode()
    content = hashlib.sha256(request.url.path.encode() + b"\n" + body).hexdigest()
    return Asked(agent_client, idempotency_key, content)


AskedNow = Annotated[Asked, Depends(_asked)]


def create_app(
    cases: Cases,
    fields: Fields,
    servers: Mapping[str, McpServer],
    lock: dict[str, Any],
    admin_token: str,
    hidden: list[str],
    agents: Mapping[str, Agent] | None = None,
    about: Mapping[str, dict[str, Any]] | None = None,
    store: ContextStore | None = None,
) -> FastAPI:
    app = FastAPI(title=lock["spec"]["name"], version=lock["spec"]["version"])
    add_problems(app, "release", trust_traces=True)
    # A container next to this one could call it past the router.
    callers = APIRouter(prefix="/v1", dependencies=[admin_only(admin_token)])

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"release": lock["hash"]}

    @app.get("/about/{what}", dependencies=[admin_only(admin_token)])
    def describe(what: str) -> dict[str, Any]:
        """A file that was generated with this release, for the router to show."""
        if what not in (about or {}):
            raise Refused(404, "this release does not have that")
        return dict((about or {})[what])

    @callers.post("/cases", status_code=202)
    def start(given: dict[str, Any], asked: AskedNow) -> dict[str, Any]:
        state = lock["spec"]["state"]
        wanted = sorted(name for name, field in state.items() if field["required"])
        needed = [name for name in wanted if state[name]["default"] is None]
        if unknown := sorted(given.keys() - set(wanted)):
            raise Refused(422, f"a case does not take: {', '.join(unknown)}")
        try:
            values = fields.check("the request", given, *needed)
            values |= fields.check("the request", given, *(given.keys() - set(needed)))
        except StateError as error:
            raise Refused(422, str(error)) from None
        return cases.start(values, lock["spec"]["start"], asked)

    @callers.get("/cases/{case}")
    def get(case: str) -> dict[str, Any]:
        return cases.get(case)

    @callers.get("/cases/{case}/context")
    def known(case: str) -> dict[str, Any]:
        return {"case": case, "snapshots": redact(cases.known(case), hidden)}

    @callers.post("/cases/{case}/decision", status_code=202)
    def decide(case: str, given: Answer, asked: AskedNow) -> dict[str, Any]:
        return cases.answer(case, given.answer, asked)

    @callers.post("/cases/{case}/retry", status_code=202)
    def retry(case: str, asked: AskedNow) -> dict[str, Any]:
        return cases.retry(case, asked)

    @callers.post("/cases/{case}/cancel", status_code=202)
    def cancel(case: str, asked: AskedNow) -> dict[str, Any]:
        return cases.cancel(case, asked)

    app.include_router(callers)

    admin = APIRouter(prefix="/admin", dependencies=[admin_only(admin_token)])

    @admin.get("/lock")
    def release() -> dict[str, Any]:
        return lock

    @admin.get("/check")
    def check(cases_of: str | None = None) -> dict[str, list[str]]:
        lost = cases.lost(cases_of) if cases_of else []
        problems, notes = _agent_problems(agents or {}, lock)
        more, others = _feature_problems(store, lock)
        problems = [*_tool_problems(servers, lock), *problems, *more, *lost]
        return {"problems": problems, "notes": [*notes, *others]}

    @admin.get("/cases/{case}/record")
    def record(case: str) -> dict[str, Any]:
        return {"lock": lock, "steps": redact(cases.record(case), hidden)}

    @admin.post("/close")
    def close() -> dict[str, str]:
        cases.close()
        return {"state": "closed"}

    @admin.post("/open")
    def open_(wanted: Opening) -> dict[str, str]:
        cases.open(wanted.after, wanted.take_cases)
        return {"state": "open"}

    app.include_router(admin)
    return app


def _tool_problems(servers: Mapping[str, McpServer], lock: dict[str, Any]) -> list[str]:
    """Tools that are not what this release was built for."""
    problems = []
    wanted = {name: tool["server"] for name, tool in lock["spec"]["tools"].items()}
    for server in sorted(set(wanted.values())):
        if server not in servers:
            problems.append(f'no address is set for the tool server "{server}"')
            continue
        try:
            offered = {tool["name"]: tool for tool in servers[server].tools()}
        except Exception as error:
            problems.append(f'the tool server "{server}" does not answer: {cause(error)}')
            continue
        for name in sorted(name for name, at in wanted.items() if at == server):
            if name not in offered:
                problems.append(f'the tool server "{server}" has no tool "{name}"')
            elif offered[name] != lock["tools"][name]:
                problems.append(f'tool "{name}" is not the one this release was built for')
    return problems


def _feature_problems(
    store: ContextStore | None, lock: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """Features that mean something else than this release expects. Like an agent, a store may be
    away."""
    wanted = lock.get("features", {})
    documents = lock["spec"].get("context", {}).get("documents")
    if not wanted and not documents:
        return [], []
    if store is None:
        return ["no address is set for the context store"], []
    offered, refused = {}, None
    try:
        if wanted:
            offered = {each["name"]: definition_hash(each) for each in store.definitions()}
        if documents:
            refused = store.refuses(documents["collection"])
    except Exception as error:
        reason = type(error).__name__
        return [], [f"the context store does not answer, so cases go on without it: {reason}"]
    problems = [refused] if refused else []
    return problems + [
        f'the feature "{name}" is not the one this release was built for'
        if name in offered
        else f'the context store has no feature "{name}"'
        for name in sorted(wanted)
        if offered.get(name) != wanted[name]
    ], []


def _agent_problems(
    agents: Mapping[str, Agent], lock: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """Other agents that are not what this release was built for, and those that are just away.

    Cases go on without an agent that is away. So that must not keep anybody from an upgrade, which
    may even be the one that repairs something.
    """
    problems, notes = [], []
    for name, card in lock.get("agents", {}).items():
        if name not in agents:
            problems.append(f'no address is set for the agent "{name}"')
            continue
        try:
            offered = agents[name].contract()
        except Exception as error:
            reason = type(error).__name__
            notes.append(f'the agent "{name}" does not answer, so cases go on without it: {reason}')
            continue
        parts = ("name", "inputSchema", "outputSchema")
        if offered is None or any(offered[part] != card[part] for part in parts):
            problems.append(f'the agent "{name}" is not the one this release was built for')
    return problems, notes
