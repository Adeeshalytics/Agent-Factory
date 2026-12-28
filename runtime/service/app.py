"""The web service around one release of an agent. Callers reach it through the router."""

import hmac
from collections.abc import Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from runtime.models import redact
from runtime.service.cases import Cases, Refused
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
            raise HTTPException(401, "the admin token is missing or wrong")

    return Depends(check)


def refused(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, Refused)
    headers = {"Retry-After": "5"} if error.status == 503 else None
    return JSONResponse({"detail": str(error)}, error.status, headers)


def create_app(
    cases: Cases,
    fields: Fields,
    servers: Mapping[str, McpServer],
    lock: dict[str, Any],
    admin_token: str,
    hidden: list[str],
) -> FastAPI:
    app = FastAPI(title=lock["spec"]["name"], version=lock["spec"]["version"])
    app.add_exception_handler(Refused, refused)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"release": lock["hash"]}

    @app.post("/v1/cases", status_code=201)
    def start(given: dict[str, Any]) -> dict[str, Any]:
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
        return cases.start(values, lock["spec"]["start"])

    @app.get("/v1/cases/{case}")
    def get(case: str) -> dict[str, Any]:
        return cases.get(case)

    @app.post("/v1/cases/{case}/decision")
    def decide(case: str, given: Answer) -> dict[str, Any]:
        return cases.answer(case, given.answer)

    @app.post("/v1/cases/{case}/retry")
    def retry(case: str) -> dict[str, Any]:
        return cases.retry(case)

    admin = APIRouter(prefix="/admin", dependencies=[admin_only(admin_token)])

    @admin.get("/lock")
    def release() -> dict[str, Any]:
        return lock

    @admin.get("/check")
    def check(cases_of: str | None = None) -> dict[str, list[str]]:
        lost = cases.lost(cases_of) if cases_of else []
        return {"problems": [*_tool_problems(servers, lock), *lost]}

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
