"""How forge signs in at a running agent."""

import os

from runtime.signin import ClientSignIn


def from_environment() -> ClientSignIn:
    """Falls back to the local Keycloak of compose.yaml. The secret is never an argument, because
    other users of the computer can read those."""
    return ClientSignIn(
        os.environ.get(
            "FORGE_TOKEN_URL",
            "http://127.0.0.1:58090/realms/agents/protocol/openid-connect/token",
        ),
        os.environ.get("FORGE_CLIENT_ID", "forge"),
        os.environ.get("FORGE_CLIENT_SECRET", "local-forge"),
    )
