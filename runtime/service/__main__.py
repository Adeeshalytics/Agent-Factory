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

from runtime.models import FakeModel, Model, ModelSettings
from runtime.service.app import create_app, result_fields
from runtime.service.cases import Cases
from runtime.service.leases import LeasedSaver
from runtime.service.store import create_checkpoint_tables, open_pool
from runtime.tools import McpServer
from runtime.tracing import send_traces


def build(package: str, lock: dict[str, Any], environment: dict[str, str]) -> tuple[FastAPI, Cases]:
    part = {name: importlib.import_module(f"{package}.{name}") for name in _PARTS}
    pool = open_pool(environment["DATABASE_URL"])
    saver = LeasedSaver(pool)
    create_checkpoint_tables(pool, saver)
    addresses = json.loads(environment.get("TOOL_SERVERS", "{}"))
    servers = {name: McpServer(url) for name, url in addresses.items()}
    model = _model(package, part["settings"].MODEL, environment)
    graph = part["graph"].build_graph(part["tools"].McpTools(servers), model, saver)
    spec = lock["spec"]
    cases = Cases(pool, graph, spec["name"], spec["version"], spec["api"], result_fields(lock))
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
    stopping = threading.Event()
    workers = [
        threading.Thread(target=cases.work_until, args=[stopping], daemon=True)
        for _ in range(int(os.environ.get("WORKERS", "4")))
    ]
    for worker in workers:
        worker.start()
    # Until the very end, because the last jobs still need their leases.
    renewing = threading.Thread(target=cases.renew_until, args=[threading.Event()], daemon=True)
    renewing.start()
    server.run()
    # A job that is cut off here is taken over once its lease has run out.
    stopping.set()
    end = time.monotonic() + 40
    for worker in workers:
        worker.join(max(0, end - time.monotonic()))
