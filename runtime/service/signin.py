"""Checks the access tokens of callers. Works with any OAuth2 server that signs them with RS256."""

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt

from runtime.service.problems import Refused

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Caller:
    client: str
    scopes: frozenset[str]

    def need(self, scope: str) -> None:
        if scope not in self.scopes:
            raise Refused(403, f'this needs a token with the scope "{scope}"')


class SignIn:
    def __init__(self, issuer: str, audience: str, keys_url: str, http: httpx.Client) -> None:
        self._issuer = issuer
        self._audience = audience
        self._keys_url = keys_url
        self._http = http
        self._keys: dict[str, Any] = {}
        self._tried_at = float("-inf")
        self._fetching = threading.Lock()

    def caller(self, authorization: str) -> Caller:
        kind, _, token = authorization.partition(" ")
        if kind.lower() != "bearer" or not token:
            raise Refused(401, "send an access token: Authorization: Bearer <token>")
        try:
            header = jwt.get_unverified_header(token)
            claims = jwt.decode(
                token,
                self._key(str(header.get("kid"))),
                # Never the one the token names, or a caller could choose how it is checked.
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
                leeway=10,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except jwt.ExpiredSignatureError:
            raise Refused(401, "the access token has expired", "token_expired") from None
        except jwt.PyJWTError:
            raise Refused(401, "the access token is not valid here", "token_invalid") from None
        client = claims.get("azp") or claims.get("client_id")
        if not isinstance(client, str) or not client:
            raise Refused(401, "the access token names no client", "token_invalid")
        return Caller(client, frozenset(str(claims.get("scope", "")).split()))

    def _key(self, name: str) -> Any:
        with self._fetching:
            # New keys appear when the server changes them. Made-up names must not make us ask
            # again and again.
            if name not in self._keys and time.monotonic() - self._tried_at > 10:
                self._tried_at = time.monotonic()
                self._fetch()
            if name in self._keys:
                return self._keys[name]
            if not self._keys:
                raise Refused(503, "sign-in is not available: try again shortly")
        raise jwt.InvalidKeyError

    def _fetch(self) -> None:
        try:
            found = self._http.get(self._keys_url).raise_for_status().json()
            keys = jwt.PyJWKSet.from_dict(found).keys
        except (httpx.HTTPError, ValueError, jwt.PyJWTError):
            # The keys from before are still good.
            log.exception("cannot get the keys of the sign-in server")
            return
        self._keys = {str(key.key_id): key.key for key in keys if key.key_type == "RSA"}
