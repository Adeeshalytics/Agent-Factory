"""Checks who is asking for documents. Works with any OAuth2 server that signs with RS256."""

import jwt
from jwt import PyJWKClient, PyJWKClientConnectionError

AUDIENCE = "context-store"
SCOPE = "documents.search"


class NotSignedIn(Exception):
    pass


class NotAllowed(Exception):
    pass


class SignInAway(Exception):
    pass


class SignIn:
    def __init__(self, issuer: str, keys_url: str) -> None:
        self._issuer = issuer
        self._keys = PyJWKClient(keys_url, timeout=5)

    def check(self, authorization: str) -> str:
        """The program that asks. It may ask for others, which is why it needs a scope for that."""
        kind, _, token = authorization.partition(" ")
        if kind.lower() != "bearer" or not token:
            raise NotSignedIn("send an access token: Authorization: Bearer <token>")
        try:
            claims = jwt.decode(
                token,
                self._keys.get_signing_key_from_jwt(token),
                algorithms=["RS256"],
                audience=AUDIENCE,
                issuer=self._issuer,
                leeway=10,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except PyJWKClientConnectionError as error:
            raise SignInAway("sign-in is not available: try again shortly") from error
        except jwt.PyJWTError as error:
            raise NotSignedIn("the access token is not valid here") from error
        if SCOPE not in str(claims.get("scope", "")).split():
            raise NotAllowed(f'this needs a token with the scope "{SCOPE}"')
        return str(claims.get("azp") or claims.get("client_id"))
