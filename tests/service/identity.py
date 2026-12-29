"""A sign-in server without a network, and a client that signs in and repeats nothing."""

import json
import time
from typing import Any
from uuid import uuid4

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from runtime.service.signin import SignIn

ISSUER = "http://sign-in/realms/agents"
EVERYTHING = "cases.write cases.approve agents.admin"


class Identity:
    def __init__(self) -> None:
        self.keys = {"k1": rsa.generate_private_key(public_exponent=65537, key_size=2048)}
        self.asked = 0
        self.is_up = True

    def sign_in(self) -> SignIn:
        http = httpx.Client(transport=httpx.MockTransport(self._answer))
        return SignIn(ISSUER, "agents", "http://sign-in/keys", http)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.asked += 1
        if not self.is_up:
            raise httpx.ConnectError("nobody is there", request=request)
        found = []
        for name, key in self.keys.items():
            public = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
            found.append({**public, "kid": name, "alg": "RS256", "use": "sig"})
        return httpx.Response(200, json={"keys": found})

    def token(
        self, client: str = "bank", scope: str = EVERYTHING, kid: str = "k1", **changes: Any
    ) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {"iss": ISSUER, "aud": "agents", "azp": client, "scope": scope}
        claims |= {"iat": now, "exp": now + 300, **changes}
        kept = {name: value for name, value in claims.items() if value is not None}
        return jwt.encode(kept, self.keys[kid], algorithm="RS256", headers={"kid": kid})

    def headers(self, client: str = "bank", scope: str = EVERYTHING) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token(client, scope)}"}


class Client(TestClient):
    """Sends a new Idempotency-Key with every POST, unless the test gives one."""

    def request(self, method: str, url: Any, **options: Any) -> Any:
        headers = dict(options.pop("headers", None) or {})
        if method == "POST":
            headers.setdefault("Idempotency-Key", uuid4().hex)
        return super().request(method, url, headers=headers, **options)
