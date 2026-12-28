"""The web service around one release of an agent."""

import hmac
from collections.abc import Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from runtime.service.cases import Cases, Refused
from runtime.state import Fields, StateError
from runtime.tools import McpServer, cause


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str


class Intake(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    open: bool
    # The release the caller means to open or close.
    release: str


def create_app(
    cases: Cases,
    fields: Fields,
    servers: Mapping[str, McpServer],
    lock: dict[str, Any],
    admin_token: str,
) -> FastAPI:
    app = FastAPI(title=lock["spec"]["name"], version=lock["spec"]["version"])

    @app.exception_handler(Refused)
    def refused(request: Request, error: Refused) -> JSONResponse:
        headers = {"Retry-After": "5"} if error.status == 503 else None
        return JSONResponse({"detail": str(error)}, error.status, headers)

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

    def admin_only(authorization: Annotated[str, Header()] = "") -> None:
        if not hmac.compare_digest(authorization.encode(), f"Bearer {admin_token}".encode()):
            raise HTTPException(401, "the admin token is missing or wrong")

    admin = APIRouter(prefix="/admin", dependencies=[Depends(admin_only)])

    @admin.get("/release")
    def release() -> dict[str, Any]:
        return lock

    @admin.get("/cases")
    def unfinished(status: str | None = None) -> dict[str, Any]:
        found = [case for case in cases.unfinished() if status in (None, case["status"])]
        return {"release": lock["hash"], "open": cases.is_open(), "cases": found}

    @admin.get("/check")
    def check() -> dict[str, list[str]]:
        return {"problems": [*_tool_problems(servers, lock), *cases.lost()]}

    @admin.put("/intake")
    def intake(wanted: Intake) -> dict[str, bool]:
        if wanted.release != lock["hash"]:
            raise Refused(409, "another release is running now")
        cases.set_open(wanted.open)
        return {"open": wanted.open}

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
