"""Starts the service: python -m runtime.service <package>, next to a release.lock."""

import importlib
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from langgraph.checkpoint.postgres import PostgresSaver

from runtime.models import FakeModel, Model, ModelSettings
from runtime.service.app import create_app
from runtime.service.cases import Cases
from runtime.service.store import open_pool
from runtime.tools import McpServer
from runtime.tracing import send_traces


def build(package: str, lock: dict[str, Any], environment: dict[str, str]) -> tuple[FastAPI, Cases]:
    part = {name: importlib.import_module(f"{package}.{name}") for name in _PARTS}
    pool = open_pool(environment["DATABASE_URL"])
    saver = PostgresSaver(pool)
    saver.setup()
    addresses = json.loads(environment.get("TOOL_SERVERS", "{}"))
    servers = {name: McpServer(url) for name, url in addresses.items()}
    model = _model(package, part["settings"].MODEL, environment)
    graph = part["graph"].build_graph(part["tools"].McpTools(servers), model, saver)
    cases = Cases(pool, graph, lock["spec"]["name"], lock["spec"]["version"])
    cases.prepare()
    app = create_app(
        cases,
        part["state"].FIELDS,
        servers,
        lock,
        environment["ADMIN_TOKEN"],
        part["settings"].REDACT,
    )
    return app, cases


def stop_when_over(cases: Cases, server: uvicorn.Server) -> None:
    """Shut down once another release has replaced this one and its last case is finished."""
    while not server.should_exit:
        try:
            # Answers that are under way are still sent.
            server.should_exit = cases.is_over()
        except Exception:
            log.exception("cannot tell whether this release is still needed")
        time.sleep(2)


log = logging.getLogger(__name__)

_PARTS = ("graph", "settings", "state", "tools")


def _model(package: str, settings: ModelSettings, environment: dict[str, str]) -> Model:
    if settings.provider == "fake":
        return FakeModel(importlib.import_module(f"{package}.extensions.fake_model").ANSWERS)
    return settings.connect(environment["MODEL_URL"], environment.get("MODEL_API_KEY", "unused"))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    release = json.loads(Path("release.lock").read_text(encoding="utf-8"))
    send_traces(release["spec"]["name"], release["spec"]["version"])
    app, cases = build(sys.argv[1], release, dict(os.environ))
    host = os.environ.get("HOST", "127.0.0.1")
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=8000))
    threading.Thread(target=stop_when_over, args=[cases, server], daemon=True).start()
    server.run()
