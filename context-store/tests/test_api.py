"""Who may search the documents."""

import json
import time
from typing import Any, cast

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from context_store.api import create_app
from context_store.signin import SignIn

ISSUER = "http://sign-in/realms/agents"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
QUESTION = {"collection": "policy", "query": "crypto", "reader": "bank"}


def token(key: Any = KEY, **changes: Any) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": "context-store",
        "azp": "fraud-triage",
        "scope": "documents.search",
        "iat": now,
        "exp": now + 60,
        **changes,
    }
    return "Bearer " + jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k"})


@pytest.fixture
def asked() -> list[tuple[Any, ...]]:
    return []


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch, asked: list[tuple[Any, ...]]) -> TestClient:
    public = {**json.loads(RSAAlgorithm.to_jwk(KEY.public_key())), "kid": "k", "use": "sig"}
    monkeypatch.setattr("jwt.PyJWKClient.fetch_data", lambda _: {"keys": [public]})

    def search(*question: Any) -> Any:
        asked.append(question)
        return [{"id": "a/b"}] if question[0] == "policy" else None

    return TestClient(create_app(cast(Any, None), search, SignIn(ISSUER, "http://sign-in/keys")))


def test_an_agent_asks_for_somebody_else(http: TestClient, asked: list[tuple[Any, ...]]) -> None:
    found = http.post("/search", json=QUESTION, headers={"Authorization": token()})
    assert found.json() == {"passages": [{"id": "a/b"}]}
    assert asked == [("policy", "crypto", "bank", 5)]
    other = {**QUESTION, "collection": "x"}
    assert http.post("/search", json=other, headers={"Authorization": token()}).status_code == 404


@pytest.mark.parametrize(
    ("sent", "status"),
    [
        ("", 401),
        ("Basic abc", 401),
        ("Bearer abc", 401),
        (token(OTHER), 401),
        (token(aud="fraud-triage"), 401),
        (token(iss="http://elsewhere"), 401),
        (token(exp=int(time.time()) - 60), 401),
        (token(scope="cases.write"), 403),
    ],
)
def test_nobody_else_can_search(
    http: TestClient, asked: list[tuple[Any, ...]], sent: str, status: int
) -> None:
    answer = http.post("/search", json=QUESTION, headers={"Authorization": sent})
    assert (answer.status_code, asked) == (status, [])


def test_without_the_sign_in_server_nobody_gets_in() -> None:
    sign_in = SignIn(ISSUER, "http://127.0.0.1:1/keys")
    http = TestClient(create_app(cast(Any, None), lambda *_: [], sign_in))
    answer = http.post("/search", json=QUESTION, headers={"Authorization": token()})
    assert answer.status_code == 503
