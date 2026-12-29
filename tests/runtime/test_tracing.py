import os
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any

import pytest
from fraud_triage.graph import build_graph
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import NoOpTracerProvider, StatusCode

from examples.handwritten.fraud_agent import FakeBank
from runtime import tracing
from tests.agents.releases import BankTools, fixed_rules


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing.use(provider)
    yield exporter
    tracing.use(NoOpTracerProvider())


CONFIG: Any = {"configurable": {"thread_id": "1"}}


def test_every_step_is_recorded_and_a_pause_is_no_error(spans: InMemorySpanExporter) -> None:
    graph = build_graph(BankTools(FakeBank()), fixed_rules, InMemorySaver())
    graph.invoke({"alert_id": "alert-1"}, CONFIG)
    graph.invoke(Command(resume="escalate"), CONFIG)

    names = [span.name for span in spans.get_finished_spans()]
    asked = "step analyst_check"
    before = ["step gather_context", "step check_sanctions", "step assess"]
    assert names == [*before, asked, asked, "step open_case"]
    assert {span.status.status_code for span in spans.get_finished_spans()} == {StatusCode.UNSET}
    assert [bool(span.attributes) for span in spans.get_finished_spans()] == [
        False, False, False, True, False, False,
    ]  # fmt: skip


def test_an_error_is_recorded_without_its_text(spans: InMemorySpanExporter) -> None:
    class Broken(BankTools):
        def get_customer(self, *, alert_id: str) -> Any:
            raise RuntimeError("account 1234 of Ada Brown")

    graph = build_graph(Broken(FakeBank()), fixed_rules, InMemorySaver())
    with pytest.raises(RuntimeError):
        graph.invoke({"alert_id": "alert-1"}, CONFIG)

    [span] = spans.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes == {"error.type": "RuntimeError"}
    assert "Ada" not in span.to_json()


def test_traces_reach_the_collector_that_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[tuple[str, bytes]] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            received.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    http = HTTPServer(("127.0.0.1", 0), Collector)
    Thread(target=http.serve_forever, daemon=True).start()
    # Both are put back after the test.
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{http.server_port}")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_COMPRESSION", "none")
    try:
        tracing.send_traces("fraud-triage", "1.0.0")
        assert os.environ["LANGSMITH_TRACING"] == "false"
        with tracing.span("case", {"agent.case": "c-1"}):
            pass
        assert isinstance(tracing._provider, TracerProvider)
        tracing._provider.shutdown()
    finally:
        tracing.use(NoOpTracerProvider())
        http.shutdown()
        http.server_close()

    [(path, body)] = received
    assert path == "/v1/traces"
    assert b"fraud-triage" in body
    assert b"c-1" in body
