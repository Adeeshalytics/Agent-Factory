"""Describes the API of an agent: as OpenAPI for people and SDKs, and as a card for other agents."""

from typing import Any

from forge.generate.bind import Bound, in_order
from forge.generate.contracts import Schema, schema_of_field
from forge.spec.models import ApprovalStep
from forge.spec.normal import NormalSpec

# Agent cards have no place for exact inputs and results, so ours carry them in an extension.
from runtime.cards import CONTRACT

TEXT: Schema = {"type": "string"}
JSON = "application/json"


def given_schema(spec: NormalSpec) -> Schema:
    """What a case starts with."""
    wanted = {name: field for name, field in sorted(spec.state.items()) if field.required}
    return {
        "type": "object",
        "properties": {name: schema_of_field(field) for name, field in wanted.items()},
        "required": [name for name, field in wanted.items() if field.default is None],
        "additionalProperties": False,
    }


def result_schema(spec: NormalSpec, bound: Bound, results: list[str]) -> Schema:
    """What a finished case has to show for it."""
    return {
        "type": "object",
        "properties": {
            name: _maybe(schema_of_field(spec.state[name]), name in bound.at_end)
            for name in results
        },
        "required": [name for name in results if name in bound.at_end],
    }


def agent_card(spec: NormalSpec, bound: Bound, results: list[str]) -> dict[str, Any]:
    """Without its address, which only the router knows."""
    description = spec.description or f"The {spec.name} agent."
    return {
        "name": spec.name,
        "description": description,
        "version": spec.version,
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extensions": [
                {
                    "uri": CONTRACT,
                    "description": "The data a message must hold, and the data of the artifact",
                    "params": {
                        "input": given_schema(spec),
                        "output": result_schema(spec, bound, results),
                    },
                }
            ],
        },
        "defaultInputModes": [JSON],
        "defaultOutputModes": [JSON],
        "skills": [
            {"id": spec.name, "name": spec.name, "description": description, "tags": ["case"]}
        ],
    }


def openapi(spec: NormalSpec, bound: Bound, results: list[str]) -> dict[str, Any]:
    gates = [step for step in in_order(spec) if isinstance(step, ApprovalStep)]
    case = {
        "id": TEXT,
        "status": {
            "type": "string",
            "enum": ["cancelled", "failed", "finished", "paused", "running"],
        },
        "step": {"type": ["string", "null"], "description": "Where the case goes on"},
        "release": TEXT,
        "result": _ref("Result"),
        "reason": {**TEXT, "description": "The kind of error a failed case stopped with"},
        "cancelling": {"type": "boolean"},
    }
    schemas: dict[str, Schema] = {
        "Given": given_schema(spec),
        "Result": result_schema(spec, bound, results),
    }
    if spec.context.features or spec.context.documents:
        schemas |= _snapshots(spec)
    if gates:
        questions = {f"{_camel(step.id)}Question": _question(step, spec, bound) for step in gates}
        schemas |= questions
        schemas["Question"] = {"anyOf": [_ref(name) for name in questions]}
        schemas["Decision"] = {
            "type": "object",
            "properties": {
                "answer": {"type": "string", "enum": sorted({a for g in gates for a in g.routes})}
            },
            "required": ["answer"],
            "additionalProperties": False,
        }
        case["question"] = _ref("Question")
    schemas["Case"] = {
        "type": "object",
        "properties": case,
        "required": ["id", "status", "step", "release"],
    }
    schemas["Problem"] = {
        "type": "object",
        "properties": {
            "type": TEXT,
            "title": TEXT,
            "status": {"type": "integer"},
            "detail": TEXT,
            "code": {**TEXT, "description": "Does not change, unlike the text"},
            "trace_id": TEXT,
        },
        "required": ["type", "title", "status", "detail", "code", "trace_id"],
    }

    start, approve = spec.api.scopes.start, spec.api.scopes.approve
    paths = {
        "/v1/cases": {"post": _operation("start", "Start a case", start, "Given")},
        "/v1/cases/{case}": {
            "get": _operation("get", "Look at a case", f"{start} or {approve}", posts=False)
        },
        "/v1/cases/{case}/decision": {
            "post": _operation("decide", "Answer the question a case waits at", approve, "Decision")
        },
        "/v1/cases/{case}/retry": {
            "post": _operation("retry", "Run the step that failed once more", start)
        },
        "/v1/cases/{case}/cancel": {"post": _operation("cancel", "Stop a case", start)},
    }
    if spec.context.features or spec.context.documents:
        summary = "What the case knew from the context store each time the model was asked"
        seen = _operation("context", summary, f"{start} or {approve}", posts=False, gives="Known")
        paths["/v1/cases/{case}/context"] = {"get": seen}
    if not gates:
        del paths["/v1/cases/{case}/decision"]
    for path, operations in paths.items():
        if "{case}" in path:
            for operation in operations.values():
                at = {"name": "case", "in": "path", "required": True, "schema": TEXT}
                operation["parameters"].insert(0, at)
    return {
        "openapi": "3.1.0",
        "info": {
            "title": spec.name,
            "version": spec.version,
            "description": spec.description or f"The {spec.name} agent.",
        },
        "security": [{"token": []}],
        "paths": paths,
        "components": {
            "securitySchemes": {"token": {"type": "http", "scheme": "bearer"}},
            "schemas": schemas,
        },
    }


def _question(step: ApprovalStep, spec: NormalSpec, bound: Bound) -> Schema:
    """What a person sees who has to decide."""
    shown = bound.shown.get(step.id)
    if shown is None:
        return {"type": "object"}
    parts = {
        each.name: _maybe(schema_of_field(spec.state[each.name]), each.certain) for each in shown
    }
    if step.id in bound.missing:
        parts["missing"] = {
            "type": "array",
            "items": {"type": "string", "enum": sorted(bound.missing[step.id])},
            "description": "Other agents that gave no answer. Do not take that for a good one",
        }
    if spec.context.features or spec.context.documents:
        parts["context"] = {"anyOf": [_ref("Snapshot"), {"type": "null"}]}
    return {"type": "object", "properties": parts, "required": list(parts)}


def _snapshots(spec: NormalSpec) -> dict[str, Schema]:
    """What a case knew. It stays the same when the store has new values."""
    feature = {
        "value": {"type": ["number", "boolean", "null"]},
        "event_time": {**TEXT, "description": "The moment the value was true for"},
        "version": {**TEXT, "description": "Changes with the way the feature is calculated"},
        "run": {**TEXT, "description": "The calculation, as OpenLineage names it"},
        "unusable": {**TEXT, "description": "Why the model was not shown the value"},
    }
    snapshot = {
        "taken_at": TEXT,
        "about": {"type": "object"},
        "features": _ref("Features"),
    }
    names = spec.context.features
    required = list(snapshot)
    more: dict[str, Schema] = {}
    if spec.context.documents:
        # Not required, because the snapshot may be from an earlier release.
        snapshot |= {"documents": _ref("Documents"), "citations": _ref("Citations")}
        more = _documents()
    step = {"step": TEXT, "release": TEXT, **snapshot}
    return {
        **more,
        "Feature": {"type": "object", "properties": feature, "required": ["value"]},
        "Features": {
            "type": "object",
            "properties": {name: _ref("Feature") for name in names},
        },
        "Snapshot": {"type": "object", "properties": snapshot, "required": required},
        "KnownAtStep": {
            "type": "object",
            "properties": step,
            "required": ["step", "release", *required],
        },
        "Known": {
            "type": "object",
            "properties": {
                "case": TEXT,
                "snapshots": {"type": "array", "items": _ref("KnownAtStep")},
            },
            "required": ["case", "snapshots"],
        },
    }


def _documents() -> dict[str, Schema]:
    """What the model was shown of the documents, and what it said about them."""

    def listed(name: str) -> Schema:
        return {"type": "array", "items": _ref(name)}

    def of(parts: dict[str, Schema], *optional: str) -> Schema:
        required = [name for name in parts if name not in optional]
        return {"type": "object", "properties": parts, "required": required}

    passage = {
        "id": TEXT,
        "title": TEXT,
        "section": TEXT,
        "text": TEXT,
        "version": {**TEXT, "description": "Changes with the text"},
    }
    documents = {
        "collection": TEXT,
        "reader": {**TEXT, "description": "Who started the case. Only what they may read is found"},
        "passages": listed("Passage"),
        "unusable": {**TEXT, "description": "Why there are no passages"},
    }
    citation = {
        "claim": TEXT,
        "passage": TEXT,
        "quote": {**TEXT, "description": "These words are in the passage"},
    }
    dropped = {"reason": TEXT}
    return {
        "Passage": of(passage, "title", "section", "version"),
        "Documents": of(documents, "unusable"),
        "Citation": of(citation),
        "DroppedCitation": of(dropped),
        "Citations": of({"kept": listed("Citation"), "dropped": listed("DroppedCitation")}),
    }


def _operation(
    name: str,
    summary: str,
    scope: str,
    body: str | None = None,
    posts: bool = True,
    gives: str = "Case",
) -> dict[str, Any]:
    found: dict[str, Any] = {
        "operationId": name,
        "summary": summary,
        "description": f"Needs the scope {scope}.",
        "parameters": [],
        "responses": {
            "202" if posts else "200": _content("The case", gives),
            "default": {
                "description": "Nothing has changed, unless the status is 502",
                "content": {"application/problem+json": {"schema": _ref("Problem")}},
            },
        },
    }
    if posts:
        key = {
            "name": "Idempotency-Key",
            "in": "header",
            "required": True,
            "schema": {"type": "string", "minLength": 1, "maxLength": 255},
            "description": "The same again if the request is repeated",
        }
        found["parameters"].append(key)
    if body:
        found["requestBody"] = {"required": True, "content": {JSON: {"schema": _ref(body)}}}
    return found


def _content(description: str, name: str) -> dict[str, Any]:
    return {"description": description, "content": {JSON: {"schema": _ref(name)}}}


def _ref(name: str) -> Schema:
    return {"$ref": f"#/components/schemas/{name}"}


def _maybe(schema: Schema, is_certain: bool) -> Schema:
    if is_certain:
        return schema
    found = {**schema, "type": [schema["type"], "null"]}
    if "enum" in schema:
        found["enum"] = [*schema["enum"], None]
    return found


def _camel(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_"))
