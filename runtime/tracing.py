"""Traces of what an agent does, in OpenTelemetry.

A trace holds names and case numbers only. What a case is about is personal data, and so may be
the text of an error.
"""

import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from functools import wraps

from langgraph.errors import GraphBubbleUp
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, Status, StatusCode

# Not the global one: libraries write their own traces there, and those may hold a case's data.
_provider: trace.TracerProvider = trace.NoOpTracerProvider()


def send_traces(agent: str, version: str) -> None:
    """Send them to the collector in OTEL_EXPORTER_OTLP_ENDPOINT. Without one, nothing is kept."""
    # LangChain would send whole cases to LangSmith by itself.
    os.environ |= {"LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false"}
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    resource = Resource.create({"service.name": agent, "service.version": version})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    use(provider)


def use(provider: trace.TracerProvider) -> None:
    global _provider
    _provider = provider


@contextmanager
def span(name: str, attributes: Mapping[str, str] | None = None) -> Iterator[Span]:
    tracer = _provider.get_tracer("agent-factory")
    with tracer.start_as_current_span(
        name, attributes=attributes, record_exception=False, set_status_on_exception=False
    ) as current:
        try:
            yield current
        except GraphBubbleUp:
            # How LangGraph stops at a question. Nothing has gone wrong.
            current.set_attribute("agent.paused", True)
            raise
        except Exception as error:
            current.set_attribute("error.type", type(error).__name__)
            current.set_status(Status(StatusCode.ERROR))
            raise


def step[**P, R](work: Callable[P, R]) -> Callable[P, R]:
    """Gives a step of the agent a span of its own."""

    @wraps(work)
    def traced(*args: P.args, **kwargs: P.kwargs) -> R:
        with span(f"step {work.__name__}"):
            return work(*args, **kwargs)

    return traced
