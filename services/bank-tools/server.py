"""MCP server in front of the bank. Agents reach the bank only through these three tools."""

import os
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

AlertId = Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,64}$")]

bank = httpx.Client(base_url=os.environ.get("BANK_URL", "http://127.0.0.1:58080"), timeout=10)
server = MCPServer("bank")


class Customer(BaseModel):
    id: str
    name: str


class Transaction(BaseModel):
    amount: float
    new_device: bool
    # Written by whoever sent the money, so it can say anything.
    note: str = ""


class CustomerFound(BaseModel):
    customer: Customer


class TransactionsFound(BaseModel):
    transactions: list[Transaction]


class CaseOpened(BaseModel):
    case_ref: str


@server.tool()
def get_customer(alert_id: AlertId) -> CustomerFound:
    """The customer an alert is about."""
    found = _json(bank.get(f"/alerts/{alert_id}/customer"))
    return CustomerFound(customer=Customer(id=found["id"], name=found["name"]))


@server.tool()
def get_transactions(alert_id: AlertId) -> TransactionsFound:
    """The recent transactions behind an alert."""
    return TransactionsFound(
        transactions=[
            Transaction(amount=found["amount"], new_device=found["newDevice"], note=found["note"])
            for found in _json(bank.get(f"/alerts/{alert_id}/transactions"))
        ]
    )


@server.tool()
def open_case(
    alert_id: AlertId,
    risk: Literal["low", "medium", "high"],
    idempotency_key: Annotated[str, Field(min_length=1, max_length=255)],
) -> CaseOpened:
    """Open a fraud case. Repeating a call with the same key returns the same case."""
    opened = _json(
        bank.post(
            "/cases",
            json={"alertId": alert_id, "risk": risk},
            headers={"Idempotency-Key": idempotency_key},
        )
    )
    return CaseOpened(case_ref=opened["reference"])


def _json(response: httpx.Response) -> Any:
    if response.is_error:
        raise ToolError(f"the bank refused the request: HTTP {response.status_code}")
    return response.json()


if __name__ == "__main__":
    server.run(
        "streamable-http",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=8000,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "bank-tools:*"]
        ),
    )
