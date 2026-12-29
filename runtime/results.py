"""What a caller sees of a finished case."""

from typing import Any


def result_fields(lock: dict[str, Any]) -> list[str]:
    """What the agent has worked out, been told by another agent or done.

    Not what it has read about somebody.
    """
    spec, found = lock["spec"], set[str]()
    for step in spec["steps"].values():
        found.update(step.get("output", []))
        schemas = [
            lock["tools"][tool].get("outputSchema") or {}
            for tool in step.get("use", [])
            if spec["tools"][tool]["access"] == "write"
        ]
        if step["type"] == "agent":
            schemas.append(lock["agents"][step["card"]]["outputSchema"])
        for schema in schemas:
            found.update(schema.get("properties", {}))
    return sorted(found & spec["state"].keys() - set(spec["guardrails"]["redact"]))
