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
from opentelemetry.context import attach, detach
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.trace import (
    NonRecordingSpan,
    Span,
    SpanContext,
    Status,
    StatusCode,
    format_trace_id,
)
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_headers = TraceContextTextMapPropagator()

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
def request_trace(
    name: str, given: str | None, attributes: Mapping[str, str] | None = None
) -> Iterator[str]:
    """Go on with a trace that began in another process or thread, or begin one. Gives its id."""
    before = _headers.extract({"traceparent": given} if given else {})
    token = attach(before)
    try:
        with span(name, attributes) as current:
            context = current.get_span_context()
            if context.is_valid:
                yield format_trace_id(context.trace_id)
                return
        # Nothing is recorded, but an error still needs an id that is the same everywhere.
        ids = RandomIdGenerator()
        made = SpanContext(ids.generate_trace_id(), ids.generate_span_id(), is_remote=False)
        with trace.use_span(NonRecordingSpan(made)):
            yield format_trace_id(made.trace_id)
    finally:
        detach(token)


def traceparent() -> str | None:
    """What request_trace needs to go on with the current trace."""
    carrier: dict[str, str] = {}
    _headers.inject(carrier)
    return carrier.get("traceparent")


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
