"""Client libraries, made from the OpenAPI description alone."""

import json
from collections.abc import Callable
from typing import Any

from forge.generate.contracts import Schema

PYTHON = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "object": "dict[str, Any]",
    "array": "list[Any]",
    "null": "None",
}
TYPESCRIPT = {
    "string": "string",
    "integer": "number",
    "number": "number",
    "boolean": "boolean",
    "object": "Record<string, unknown>",
    "array": "unknown[]",
    "null": "null",
}


def python_type(schema: Schema) -> str:
    def array(item: str) -> str:
        return f"list[{item}]"

    def either(values: list[Any]) -> str:
        said = [json.dumps(value, ensure_ascii=False) for value in values if value is not None]
        return f"Literal[{', '.join(said)}]" + (" | None" if None in values else "")

    return _type(schema, PYTHON, array, either)


def typescript_type(schema: Schema) -> str:
    def array(item: str) -> str:
        return f"Array<{item}>"

    def either(values: list[Any]) -> str:
        return " | ".join(json.dumps(value, ensure_ascii=False) for value in values)

    return _type(schema, TYPESCRIPT, array, either)


def _type(
    schema: Schema,
    names: dict[str, str],
    array: Callable[[str], str],
    either: Callable[[list[Any]], str],
) -> str:
    if "$ref" in schema:
        return str(schema["$ref"]).rsplit("/", 1)[-1]
    if "anyOf" in schema:
        return " | ".join(_type(each, names, array, either) for each in schema["anyOf"])
    if "enum" in schema:
        return either(schema["enum"])
    if schema["type"] == "array" and "items" in schema:
        return array(_type(schema["items"], names, array, either))
    types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    return " | ".join(names[each] for each in types)


def _type_name(operation: dict[str, Any]) -> str:
    """What a request that went well is answered with."""
    good = next(answer for status, answer in operation["responses"].items() if status != "default")
    schema = next(iter(good["content"].values()))["schema"]
    return str(schema["$ref"]).rsplit("/", 1)[-1]


def parts(api: dict[str, Any]) -> dict[str, Any]:
    """What the templates need: the named types, and one method for each operation."""
    types = []
    for name, schema in api["components"]["schemas"].items():
        required = schema.get("required", [])
        fields = [
            {"name": n, "schema": s, "required": n in required, "text": s.get("description")}
            for n, s in schema.get("properties", {}).items()
        ]
        types.append({"name": name, "schema": schema, "fields": fields})
    operations = []
    for path, methods in api["paths"].items():
        for method, operation in methods.items():
            body = operation.get("requestBody")
            schema = body and next(iter(body["content"].values()))["schema"]
            operations.append(
                {
                    "name": operation["operationId"],
                    "summary": f"{operation['summary']}.",
                    "method": method.upper(),
                    "path": path,
                    "of_case": "{case}" in path,
                    "body": schema,
                    "gives": _type_name(operation),
                }
            )
    return {"api": api, "types": types, "operations": operations}
