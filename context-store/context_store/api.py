"""What agents ask: which features there are, and what they say about one customer now."""

from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict

from context_store.features import FEATURES
from context_store.online import Online


class Wanted(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # A request body, because an address ends up in logs.
    customer_id: str


def create_app(online: Online) -> FastAPI:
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

    return app
