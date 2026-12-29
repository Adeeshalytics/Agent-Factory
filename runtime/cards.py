"""The part of an agent card that says exactly what the agent takes and gives back."""

from typing import Any

CONTRACT = "urn:agent-factory:contract:v1"


def contract_in(card: dict[str, Any]) -> dict[str, Any] | None:
    """The contract in the form that tools have too. None if the card has none."""
    for extension in card.get("capabilities", {}).get("extensions", []):
        if extension.get("uri") == CONTRACT:
            return {
                "name": card["name"],
                "description": card.get("description", ""),
                "inputSchema": extension["params"]["input"],
                "outputSchema": extension["params"]["output"],
            }
    return None


def plain(value: Any) -> Any:
    """A2A sends every number as a decimal one. Turn the whole ones back."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {name: plain(each) for name, each in value.items()}
    if isinstance(value, list):
        return [plain(each) for each in value]
    return value
