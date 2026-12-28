"""Starts the service: python -m runtime.service <package>, next to a release.lock."""

import importlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from runtime.models import FakeModel, Model, ModelSettings
from runtime.service.app import create_app
from runtime.service.cases import Cases
from runtime.tools import McpServer


def build(package: str, lock: dict[str, Any], environment: dict[str, str]) -> FastAPI:
    part = {name: importlib.import_module(f"{package}.{name}") for name in _PARTS}
    pool = ConnectionPool(
        environment["DATABASE_URL"],
        connection_class=Connection[DictRow],
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        min_size=1,
        max_size=10,
        open=True,
    )
    pool.wait(timeout=30)
    saver = PostgresSaver(pool)
    saver.setup()
    addresses = json.loads(environment.get("TOOL_SERVERS", "{}"))
    servers = {name: McpServer(url) for name, url in addresses.items()}
    model = _model(package, part["settings"].MODEL, environment)
    graph = part["graph"].build_graph(part["tools"].McpTools(servers), model, saver)
    cases = Cases(pool, graph, lock["spec"]["name"], lock["spec"]["version"])
    cases.prepare()
    return create_app(cases, part["state"].FIELDS, servers, lock, environment["ADMIN_TOKEN"])


_PARTS = ("graph", "settings", "state", "tools")


def _model(package: str, settings: ModelSettings, environment: dict[str, str]) -> Model:
    if settings.provider == "fake":
        return FakeModel(importlib.import_module(f"{package}.extensions.fake_model").ANSWERS)
    return settings.connect(environment["MODEL_URL"], environment.get("MODEL_API_KEY", "unused"))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    release = json.loads(Path("release.lock").read_text(encoding="utf-8"))
    app = build(sys.argv[1], release, dict(os.environ))
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=8000)
