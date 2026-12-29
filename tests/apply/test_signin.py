from typing import Any

import httpx
import pytest

from forge.apply.agent import AgentRefused, RunningAgent
from forge.apply.signin import ClientSignIn, SignInError


def test_a_token_is_used_until_it_is_about_to_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    now, given = [0.0], []

    def post(url: str, **sent: Any) -> httpx.Response:
        given.append(sent["auth"])
        content = {"access_token": f"token-{len(given)}", "expires_in": 300}
        return httpx.Response(200, json=content, request=httpx.Request("POST", url))

    monkeypatch.setattr("forge.apply.signin.httpx.post", post)
    monkeypatch.setattr("forge.apply.signin.time.monotonic", lambda: now[0])
    sign_in = ClientSignIn("http://sign-in", "forge", "secret")

    assert [sign_in.token(), sign_in.token()] == ["token-1", "token-1"]
    now[0] = 271
    assert sign_in.token() == "token-2"
    assert given == [("forge", "secret")] * 2


def test_a_failed_sign_in_says_where_and_not_the_secret() -> None:
    sign_in = ClientSignIn("http://127.0.0.1:1/token", "forge", "hunter2")

    with pytest.raises(SignInError, match="cannot sign in as forge at http://127.0.0.1:1") as error:
        sign_in.token()
    assert "hunter2" not in str(error.value)
    with pytest.raises(AgentRefused, match="cannot sign in"):
        RunningAgent("http://127.0.0.1:1", sign_in).states()
