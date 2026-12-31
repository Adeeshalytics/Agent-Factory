"""What agents ask: which features there are, what they say about one customer, and what the bank's
documents say."""

import logging
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from context_store.features import FEATURES
from context_store.online import Online
from context_store.signin import NotAllowed, NotSignedIn, SignIn, SignInAway

log = logging.getLogger(__name__)

# Collection, question, reader, how many.
Search = Callable[[str, str, str, int], list[dict[str, Any]] | None]


class Wanted(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # A request body, because an address ends up in logs.
    customer_id: str


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")
    collection: str
    query: str = Field(max_length=4000)
    top_k: int = Field(default=5, gt=0, le=20)
    # For whom the agent asks. Empty for nobody, who only sees what is open to everyone.
    reader: str = ""


def create_app(online: Online, search: Search, sign_in: SignIn) -> FastAPI:
    app = FastAPI(title="context store")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/features")
    def features() -> dict[str, Any]:
        return {"features": [feature.described() for feature in FEATURES]}

    @app.post("/read")
    def read(wanted: Wanted) -> dict[str, Any]:
        """A feature that has no value is left out."""
        return {"features": online.read(wanted.customer_id)}

    @app.post("/search")
    def find(asked: Question, authorization: Annotated[str, Header()] = "") -> dict[str, Any]:
        try:
            agent = sign_in.check(authorization)
        except NotSignedIn as error:
            raise HTTPException(401, str(error), {"WWW-Authenticate": "Bearer"}) from None
        except NotAllowed as error:
            raise HTTPException(403, str(error)) from None
        except SignInAway as error:
            raise HTTPException(503, str(error)) from None
        found = search(asked.collection, asked.query, asked.reader, asked.top_k)
        if found is None:
            raise HTTPException(404, f'there is no collection "{asked.collection}"')
        # Without the question, which is about a customer.
        log.info("%s for %r: %s", agent, asked.reader, [each["id"] for each in found])
        return {"passages": found}

    return app
