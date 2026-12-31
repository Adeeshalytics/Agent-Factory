"""The tables of the context store, and the moment up to which they are complete."""

from datetime import datetime
from typing import Any, LiteralString, cast

import psycopg
from psycopg import Connection, sql
from psycopg.rows import DictRow, dict_row

from context_store.features import FEATURES

Db = Connection[DictRow]

TABLES = """
CREATE TABLE IF NOT EXISTS batches (
    -- Its raw file in the object storage.
    id text PRIMARY KEY,
    -- loaded: its good rows are in use
    -- stopped: too many bad rows, so none is used until somebody decides
    -- dropped: somebody decided against it
    status text NOT NULL CHECK (status IN ('loaded', 'stopped', 'dropped')),
    good int NOT NULL,
    bad int NOT NULL,
    -- How far everything was complete when it was stopped.
    held_at timestamptz,
    run_id text NOT NULL,
    loaded_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS transactions (
    id text PRIMARY KEY,
    customer_id text NOT NULL,
    amount float8 NOT NULL,
    country text NOT NULL,
    device_id text NOT NULL,
    occurred_at timestamptz NOT NULL,
    batch text NOT NULL REFERENCES batches
);
CREATE INDEX IF NOT EXISTS transactions_of_customer ON transactions (customer_id, occurred_at);
CREATE TABLE IF NOT EXISTS quarantine (
    batch text NOT NULL REFERENCES batches,
    line int NOT NULL,
    reason text NOT NULL,
    content text NOT NULL,
    PRIMARY KEY (batch, line)
);
-- How far the live events have been read. One row.
CREATE TABLE IF NOT EXISTS progress (
    only_one boolean PRIMARY KEY DEFAULT true CHECK (only_one),
    up_to timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS customer_features (
    customer_id text NOT NULL,
    -- The moment the values are true for, not the moment they were calculated.
    event_time timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    -- The calculation, as the lineage names it.
    run_id text NOT NULL,
    -- The version of each feature definition, as JSON.
    versions text NOT NULL,
    PRIMARY KEY (customer_id, event_time)
);
CREATE TABLE IF NOT EXISTS documents (
    collection text NOT NULL,
    name text NOT NULL,
    title text NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (collection, name)
);
CREATE TABLE IF NOT EXISTS passages (
    collection text NOT NULL,
    document text NOT NULL,
    id text NOT NULL,
    title text NOT NULL,
    section text NOT NULL,
    text text NOT NULL,
    -- Changes with the text, so an old citation can be told from a new one.
    version text NOT NULL,
    words tsvector NOT NULL GENERATED ALWAYS AS
        (to_tsvector('english', title || ' ' || section || ' ' || text)) STORED,
    meaning vector(384) NOT NULL,
    PRIMARY KEY (collection, id),
    FOREIGN KEY (collection, document) REFERENCES documents ON DELETE CASCADE
);
-- Who may read which document. Without a row, nobody.
CREATE TABLE IF NOT EXISTS document_access (
    collection text NOT NULL,
    document text NOT NULL,
    reader text NOT NULL,
    PRIMARY KEY (collection, document, reader),
    FOREIGN KEY (collection, document) REFERENCES documents ON DELETE CASCADE
);
"""
COLUMNS: dict[str, LiteralString] = {"integer": "bigint", "number": "float8", "boolean": "boolean"}


def connect(url: str) -> Db:
    return psycopg.connect(url, autocommit=True, row_factory=cast(Any, dict_row))


def create_database(url: str) -> None:
    """Make the database if it is not there. PostgreSQL has no IF NOT EXISTS for this."""
    parts = psycopg.conninfo.conninfo_to_dict(url)
    name = str(parts["dbname"])
    with psycopg.connect(url, dbname="postgres", autocommit=True) as db:
        if db.execute("SELECT FROM pg_database WHERE datname = %s", [name]).fetchone() is None:
            db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


def create_tables(db: Db) -> None:
    db.execute("CREATE EXTENSION IF NOT EXISTS vector")
    db.execute(TABLES, prepare=False)
    db.execute("CREATE SCHEMA IF NOT EXISTS feast")
    for feature in FEATURES:
        db.execute(
            sql.SQL("ALTER TABLE customer_features ADD COLUMN IF NOT EXISTS {} {}").format(
                sql.Identifier(feature.name), sql.SQL(COLUMNS[feature.type])
            )
        )


def move_on(db: Db, up_to: datetime) -> None:
    """All live events before this moment have been read."""
    db.execute(
        "INSERT INTO progress (up_to) VALUES (%s) ON CONFLICT (only_one)"
        " DO UPDATE SET up_to = greatest(progress.up_to, excluded.up_to)",
        [up_to],
    )


def complete_up_to(db: Db) -> datetime | None:
    """The moment up to which every payment is known, or nothing if that cannot be said.

    A stopped batch holds this back: the payments in it happened, and nobody has counted them.
    """
    row = db.execute(
        "SELECT date_trunc('second', least(up_to,"
        " (SELECT min(held_at) FROM batches WHERE status = 'stopped'))) AS at,"
        " EXISTS (SELECT FROM batches WHERE status = 'stopped' AND held_at IS NULL) AS unknown"
        " FROM progress"
    ).fetchone()
    return None if row is None or row["unknown"] else row["at"]
