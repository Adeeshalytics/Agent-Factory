"""Where everything is. The defaults are the ports that compose.yaml opens on this computer."""

import os
from dataclasses import dataclass, field


def _of(name: str, default: str) -> str:
    return field(default_factory=lambda: os.environ.get(name) or default)


@dataclass(frozen=True)
class Settings:
    database: str = _of(
        "CONTEXT_DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:55432/context"
    )
    kafka: str = _of("KAFKA_SERVERS", "127.0.0.1:59092")
    topic: str = _of("KAFKA_TOPIC", "transactions")
    storage: str = _of("STORAGE_ADDRESS", "127.0.0.1:59000")
    storage_user: str = _of("STORAGE_USER", "local-storage")
    storage_password: str = _of("STORAGE_PASSWORD", "local-storage-secret")
    bucket: str = _of("STORAGE_BUCKET", "raw")
    models: str = _of("MODELS_FOLDER", "models")
    issuer: str = _of("OAUTH_ISSUER", "http://127.0.0.1:58090/realms/agents")
    keys_url: str = _of(
        "OAUTH_KEYS_URL", "http://127.0.0.1:58090/realms/agents/protocol/openid-connect/certs"
    )
    # Without a collector of lineage, everything else still works.
    lineage: str = field(default_factory=lambda: os.environ.get("OPENLINEAGE_URL", ""))
    # Seconds between two calculations.
    refresh: str = _of("REFRESH_SECONDS", "60")
