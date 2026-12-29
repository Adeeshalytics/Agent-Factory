"""MCP server with a made-up sanctions list. No entry stands for a real person or company."""

import os
import re
from difflib import get_close_matches
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

server = MCPServer("sanctions-list")


class Customer(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=500)]


class Entry(BaseModel):
    reference: str
    name: str
    also_known_as: list[str]


class EntriesFound(BaseModel):
    entries: list[Entry]


ENTRIES = [
    Entry(reference="L-001", name="Viktor Example", also_known_as=["V. Example", "Victor Exampel"]),
    Entry(reference="L-002", name="Zora Placeholder", also_known_as=["Zora Marie Placeholder"]),
    Entry(reference="L-003", name="José Muster", also_known_as=[]),
    Entry(reference="L-004", name="Fictional Trading Ltd", also_known_as=["Fictional Trading"]),
]


@server.tool()
def search_list(customer: Customer) -> EntriesFound:
    """Every entry with a word like one in the name. Whether it is the same person is not said."""
    asked = _words(customer.name)
    return EntriesFound(
        entries=[
            entry
            for entry in ENTRIES
            if any(
                get_close_matches(word, _words(" ".join([entry.name, *entry.also_known_as])))
                for word in asked
            )
        ]
    )


def _words(name: str) -> list[str]:
    return re.findall(r"\w{2,}", name.casefold())


if __name__ == "__main__":
    server.run(
        "streamable-http",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=8000,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "sanctions-list:*"]
        ),
    )
