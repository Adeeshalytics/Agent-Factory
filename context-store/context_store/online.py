"""The latest values, in Feast. It is asked by customer and answers with the times of the values."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from feast import Entity, FeatureStore, FeatureView, Field, RepoConfig, ValueType
from feast.infra.offline_stores.contrib.postgres_offline_store.postgres_source import (
    PostgreSQLSource,
)
from feast.types import Bool, Float64, Int64, String
from psycopg.conninfo import conninfo_to_dict

from context_store.features import FEATURES, KEY
from context_store.lineage import NAMESPACE
from context_store.settings import Settings

VIEW = "customer"
TYPES = {"integer": Int64, "number": Float64, "boolean": Bool}


class Online:
    def __init__(self, settings: Settings) -> None:
        at = conninfo_to_dict(settings.database)
        place: dict[str, Any] = {
            "type": "postgres",
            "host": at["host"],
            "port": int(at.get("port") or 5432),
            "database": at["dbname"],
            "user": at["user"],
            "password": at["password"],
            "sslmode": at.get("sslmode") or "prefer",
            # Requests come at the same time.
            "conn_type": "pool",
        }
        address = settings.database.replace("postgresql://", "postgresql+psycopg://", 1)
        separator = "&" if "?" in address else "?"
        options: dict[str, Any] = {
            "project": NAMESPACE,
            "provider": "local",
            "registry": {
                "registry_type": "sql",
                "path": f"{address}{separator}options=-csearch_path%3Dfeast",
                "cache_ttl_seconds": 60,
            },
            "online_store": {**place, "db_schema": "feast"},
            "offline_store": {**place, "db_schema": "public"},
            "entity_key_serialization_version": 3,
        }
        if settings.lineage:
            options["openlineage"] = {
                "enabled": True,
                "transport_type": "http",
                "transport_url": settings.lineage,
                "namespace": NAMESPACE,
            }
        self._feast = FeatureStore(config=RepoConfig(repo_path=Path.cwd(), **options))

    def prepare(self) -> None:
        customer = Entity(name=VIEW, join_keys=[KEY], value_type=ValueType.STRING)
        source = PostgreSQLSource(
            name="customer_features",
            table="customer_features",
            timestamp_field="event_time",
            created_timestamp_column="created_at",
        )
        view = FeatureView(
            name=VIEW,
            entities=[customer],
            # Every feature has a limit of its own, which the agent applies. An old value is still
            # given out, so that a person can see it.
            ttl=timedelta(0),
            schema=[
                *(Field(name=f.name, dtype=TYPES[f.type], description=f.description)
                  for f in FEATURES),
                Field(name="run_id", dtype=String),
                Field(name="versions", dtype=String),
            ],
            source=source,
        )  # fmt: skip
        self._feast.apply([customer, source, view])

    def publish(self, at: datetime) -> None:
        """Hand out the values that were calculated for this moment."""
        self._feast.materialize(at - timedelta(seconds=1), at)

    def read(self, customer: str) -> dict[str, dict[str, Any]]:
        """Each feature that has a value, with the time and the calculation it comes from."""
        names = [*(feature.name for feature in FEATURES), "run_id", "versions"]
        found = self._feast.get_online_features(
            features=[f"{VIEW}:{name}" for name in names], entity_rows=[{KEY: customer}]
        ).to_dict(include_event_timestamps=True)
        values = {name: found[name][0] for name in names}
        if values["run_id"] is None:
            return {}
        at = datetime.fromtimestamp(found["run_id__ts"][0], UTC).isoformat()
        versions = json.loads(values["versions"])
        return {
            feature.name: {
                "value": values[feature.name],
                "event_time": at,
                "version": versions.get(feature.name),
                "run": values["run_id"],
            }
            for feature in FEATURES
            if values[feature.name] is not None
        }
