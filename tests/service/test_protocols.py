"""What other programs see of an agent: its card, A2A, MCP and the generated clients."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fraud_triage_client import ApiError, Client
from jsonschema import Draft202012Validator
from mcp import Client as McpClient
from mcp.client.streamable_http import streamable_http_client
from typer.testing import CliRunner

from forge.cli import app
from runtime.service.store import Pool
from tests.service.test_service import agent, pool
from tests.service.test_side_by_side import World
from tests.service.two_agents import Sanctions, served

__all__ = ["agent", "pool"]

V1 = {"A2A-Version": "1.0"}
VIKTOR = {"customer": {"name": "Viktor Example"}}


@pytest.fixture
def sanctions(pool: Pool) -> Sanctions:
    return Sanctions(pool)


@pytest.fixture
def fraud(pool: Pool, agent: str) -> World:
    world = World(pool, agent)
    world.add("1.0.0").cases.open()
    return world


def rpc(world: World, method: str, params: Any, *who: str) -> Any:
    call = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    answer = world.client(*who).post("/a2a", json=call, headers=V1)
    assert answer.status_code == 200, answer.text
    return answer.json()


def message(data: Any, key: str = "m-1", **more: Any) -> dict[str, Any]:
    return {
        "message": {"messageId": key, "role": "ROLE_USER", "parts": [{"data": data}], **more},
        "configuration": {"returnImmediately": True},
    }


def test_anybody_can_read_the_card_but_nothing_else(sanctions: Sanctions) -> None:
    http = sanctions.world.client()
    http.headers.pop("Authorization")

    card = http.get("/.well-known/agent-card.json").json()
    assert (card["name"], card["version"]) == ("sanctions-check", "1.0.2")
    assert card["supportedInterfaces"][0]["url"] == "http://testserver/a2a"
    assert "x-generated" not in card
    assert http.get("/openapi.json").json()["info"]["title"] == "sanctions-check"
    for path in ("/a2a", "/mcp"):
        assert http.post(path, json={}).status_code == 401
    # The release has them too, but it is not for callers.
    assert http.get("/about/openapi").status_code == 404


def test_the_card_the_fraud_agent_was_built_with_is_still_right(
    sanctions: Sanctions, tmp_path: Path
) -> None:
    folder = Path("agents/fraud-triage")
    shutil.copytree(folder / "prompts", tmp_path / "prompts")
    shutil.copy(folder / "agent.yaml", tmp_path)
    spec = str(tmp_path / "agent.yaml")
    with served(sanctions.world.app) as url:
        done = CliRunner().invoke(app, ["fetch-card", spec, "sanctions-check", url])
        assert done.exit_code == 0, done.output
        wrong = CliRunner().invoke(app, ["fetch-card", spec, "somebody", url])
        assert (wrong.exit_code, "no step in" in wrong.stderr) == (1, True)
    away = CliRunner().invoke(app, ["fetch-card", spec, "sanctions-check", "http://127.0.0.1:1"])
    assert (away.exit_code, "cannot read the card" in away.stderr) == (1, True)

    name = "cards/sanctions-check.json"
    assert json.loads((tmp_path / name).read_text()) == json.loads((folder / name).read_text())


def test_a_task_is_a_case(sanctions: Sanctions) -> None:
    world = sanctions.world
    started = rpc(world, "SendMessage", message(VIKTOR))["result"]["task"]
    assert started["status"]["state"] == "TASK_STATE_WORKING"
    assert rpc(world, "SendMessage", message(VIKTOR))["result"]["task"]["id"] == started["id"]
    sanctions.release.work()

    done = rpc(world, "GetTask", {"id": started["id"]})["result"]

    assert done["status"]["state"] == "TASK_STATE_COMPLETED"
    assert done["artifacts"][0]["parts"][0]["data"] == {"sanctions": "match"}
    assert world.get(started["id"])["status"] == "finished"
    # Counted against the limit of the client, like every request.
    assert {client for client, _ in world.limits} == {"bank"}


def test_a_question_is_shown_but_no_message_answers_it(fraud: World) -> None:
    task = rpc(fraud, "SendMessage", message({"alert_id": "alert-1"}))["result"]["task"]["id"]
    fraud.up["1.0.0"].work()

    waiting = rpc(fraud, "GetTask", {"id": task})["result"]
    assert waiting["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    shown = waiting["status"]["message"]["parts"][0]["data"]["question"]
    assert shown["risk"] == "medium"

    refused = rpc(fraud, "SendMessage", message({"answer": "escalate"}, "m-2", taskId=task))
    assert "a person has to answer" in refused["error"]["message"]
    assert fraud.get(task)["status"] == "paused"
    cancelled = rpc(fraud, "CancelTask", {"id": task})["result"]
    assert cancelled["status"]["state"] == "TASK_STATE_CANCELED"


def test_a2a_refuses_what_the_api_refuses(sanctions: Sanctions) -> None:
    world = sanctions.world

    def code(method: str, params: Any, *who: str) -> int:
        return int(rpc(world, method, params, *who)["error"]["code"])

    not_found, invalid_params, invalid_request = -32001, -32602, -32600
    assert code("GetTask", {"id": "nope"}) == not_found
    assert code("SendMessage", message({"customer": 5})) == invalid_params
    assert code("SendMessage", message({**VIKTOR, "more": 1}, "m-3")) == invalid_params
    assert code("SendMessage", message(VIKTOR, "m-4"), "analyst", "cases.approve") == (
        invalid_request
    )
    task = rpc(world, "SendMessage", message(VIKTOR, "m-5"))["result"]["task"]["id"]
    # Somebody else's case does not exist.
    assert code("GetTask", {"id": task}, "stranger", "cases.write") == not_found
    # The same key for something else.
    other = message({"customer": {"name": "Ada"}}, "m-5")
    assert "error" in rpc(world, "SendMessage", other)
    assert "error" in rpc(world, "SendStreamingMessage", message(VIKTOR, "m-6"))


def test_a_large_or_broken_request_is_refused(sanctions: Sanctions) -> None:
    http = sanctions.world.http
    for path in ("/a2a", "/mcp"):
        assert http.post(path, content=b"x" * 1_000_001, headers=V1).status_code == 413
    assert "error" in http.post("/a2a", content=b"{", headers=V1).json()


def test_other_agents_can_use_the_agent_as_tools(fraud: World) -> None:
    async def use(url: str) -> None:
        headers = fraud.identity.headers("helper", "cases.write")
        async with (
            httpx2.AsyncClient(headers=headers) as http,
            McpClient(streamable_http_client(f"{url}/mcp", http_client=http)) as mcp,
        ):
            tools = {tool.name: tool for tool in (await mcp.list_tools()).tools}
            # Nothing here approves.
            assert tools.keys() == {"start_case", "get_case", "cancel_case"}
            assert tools["start_case"].input_schema["required"] == ["alert_id", "idempotency_key"]

            given = {"alert_id": "alert-1", "idempotency_key": "k-1"}
            first, again = [await mcp.call_tool("start_case", given) for _ in range(2)]
            assert first.structured_content and first.structured_content["status"] == "running"
            case = first.structured_content["id"]
            assert again.structured_content and again.structured_content["id"] == case
            await asyncio.to_thread(fraud.up["1.0.0"].work)
            waiting = (await mcp.call_tool("get_case", {"case": case})).structured_content
            assert waiting and waiting["question"]["risk"] == "medium"

            refused = await mcp.call_tool("start_case", {"alert_id": "alert-1"})
            assert refused.is_error
            unknown = await mcp.call_tool("get_case", {"case": "nope"})
            assert unknown.is_error and "not_found" in str(unknown.content)
            stopped = (await mcp.call_tool("cancel_case", {"case": case})).structured_content
            assert stopped and stopped["status"] == "cancelled"

    with served(fraud.app) as url:
        asyncio.run(use(url))


def test_the_python_client_takes_a_case_to_its_end(fraud: World) -> None:
    release = fraud.up["1.0.0"]
    api = json.loads(Path("agents/fraud-triage/fraud_triage/openapi.json").read_text("utf-8"))

    def check(case: Any) -> None:
        schema = {"$ref": "#/components/schemas/Case", "components": api["components"]}
        Draft202012Validator(schema).validate(case)

    with served(fraud.app) as url:
        client = Client(url, lambda: fraud.identity.token())
        case = client.start({"alert_id": "alert-1"}, key="k-1")
        assert client.start({"alert_id": "alert-1"}, key="k-1")["id"] == case["id"]
        check(case)
        with pytest.raises(TimeoutError):
            client.wait(case["id"], timeout=0.2)
        release.work()
        paused = client.wait(case["id"])
        check(paused)
        assert paused["question"]["missing"] == []
        client.decide(case["id"], {"answer": "escalate"})
        release.work()
        done = client.wait(case["id"])
        check(done)
        assert (done["status"], done["result"]["decision"]) == ("finished", "escalate")
        known = client.context(case["id"])
        schema = {"$ref": "#/components/schemas/Known", "components": api["components"]}
        Draft202012Validator(schema).validate(known)
        assert [each["step"] for each in known["snapshots"]] == ["assess"]
        # Cases of others look as if they did not exist.
        with pytest.raises(ApiError) as hidden:
            other = Client(url, lambda: fraud.identity.token("stranger", "cases.write"))
            other.context(case["id"])
        assert hidden.value.status == 404

        with pytest.raises(ApiError) as refused:
            client.cancel(case["id"])
        assert refused.value.status == 409 and refused.value.trace_id
        # Nobody is there for a moment.
        del fraud.up["1.0.0"]
        fraud.meanwhile = lambda: None
        with pytest.raises(ApiError) as away:
            Client(url, lambda: fraud.identity.token(), tries=2).start({"alert_id": "alert-1"})
        assert away.value.status in (502, 503)


SCRIPT = """
import { ApiError, Client } from "%s";
const client = new Client(process.argv[2], () => process.argv[3]);
const started = await client.start({ alert_id: "alert-1" }, "k-ts");
const again = await client.start({ alert_id: "alert-1" }, "k-ts");
const paused = await client.wait(started.id);
await client.decide(started.id, { answer: "escalate" });
const done = await client.wait(started.id);
let code = "";
try { await client.get("nope"); }
catch (error) { if (error instanceof ApiError) code = error.code; }
const known = await client.context(started.id);
if (known.snapshots[0]?.step !== "assess") code = "no snapshot";
console.log(JSON.stringify([started.id === again.id, paused.question?.risk, done.status, code]));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_the_typescript_client_takes_a_case_to_its_end(fraud: World, tmp_path: Path) -> None:
    library = Path("agents/fraud-triage/sdk/fraud_triage_client.ts").resolve()
    script = tmp_path / "use.mts"
    script.write_text(SCRIPT % library.as_uri(), encoding="utf-8")
    node = shutil.which("node")
    assert node
    release = fraud.up["1.0.0"]
    with served(fraud.app) as url:
        command = [node, str(script), url, fraud.identity.token()]
        running = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        while running.poll() is None:
            release.work()
        out, errors = running.communicate()
    assert running.returncode == 0, errors.decode()
    assert json.loads(out) == [True, "medium", "finished", "not_found"]
