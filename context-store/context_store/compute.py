"""Calculates the features of every customer as of one moment, and keeps all earlier ones."""

import json
from datetime import datetime

from psycopg import sql

from context_store.features import FEATURES, LATEST, SEEN, VERSIONS
from context_store.lineage import Lineage
from context_store.tables import Db


def compute(db: Db, lineage: Lineage, at: datetime) -> str:
    """Gives the id of the run."""
    names = [feature.name for feature in FEATURES]
    # The calculations are fixed texts of this package.
    values = [sql.SQL(feature.sql) for feature in FEATURES]
    query = sql.SQL(
        "WITH seen AS ({seen}), latest AS ({latest})"
        " INSERT INTO customer_features (customer_id, event_time, run_id, versions, {names})"
        " SELECT customer_id, %(at)s, %(run)s, %(versions)s, {values} FROM latest"
        " ON CONFLICT (customer_id, event_time) DO NOTHING"
    ).format(
        seen=sql.SQL(SEEN),
        latest=sql.SQL(LATEST),
        names=sql.SQL(", ").join(map(sql.Identifier, names)),
        values=sql.SQL(", ").join(values),
    )
    with lineage.run(
        "compute_features", {"transactions": None}, {"customer_features": at.isoformat()}
    ) as run_id:
        given = {"at": at, "run": run_id, "versions": json.dumps(VERSIONS, sort_keys=True)}
        db.execute(query, given)
    return run_id
