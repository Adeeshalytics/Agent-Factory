"""Gets access tokens for forge with OAuth2 client credentials."""

import os
import time

import httpx


class SignInError(Exception):
    pass


class ClientSignIn:
    def __init__(self, token_url: str, client: str, secret: str) -> None:
        self._token_url = token_url
        self._client = client
        self._secret = secret
        self._token = ""
        self._good_until = 0.0

    def token(self) -> str:
        """A token that lasts long enough for one request. An upgrade may outlive several."""
        if time.monotonic() >= self._good_until:
            try:
                answer = httpx.post(
                    self._token_url,
                    data={"grant_type": "client_credentials"},
                    auth=(self._client, self._secret),
                )
                found = answer.raise_for_status().json()
                self._token = found["access_token"]
                self._good_until = time.monotonic() + found["expires_in"] - 30
            except (httpx.HTTPError, ValueError, KeyError) as error:
                raise SignInError(
                    f"cannot sign in as {self._client} at {self._token_url}: {error}"
                ) from error
        return self._token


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
