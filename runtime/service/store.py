"""The tables that all releases of an agent and its router share.

Releases of different ages use them at the same time, so a later version may only add to them.
"""

from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

Pool = ConnectionPool[Connection[DictRow]]

TABLES = """
CREATE TABLE IF NOT EXISTS cases (
    agent text NOT NULL,
    id text NOT NULL,
    status text NOT NULL CHECK (status IN ('running', 'paused', 'failed', 'finished')),
    -- Where the case goes on. Empty if it never will.
    step text,
    -- The only release that may move the case.
    release text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent, id)
);
CREATE INDEX IF NOT EXISTS unfinished_cases ON cases (agent) WHERE step IS NOT NULL;
CREATE TABLE IF NOT EXISTS releases (
    agent text NOT NULL,
    release text NOT NULL,
    -- new: started, but never opened
    -- open: takes new cases and answers
    -- closed: takes neither for now
    -- draining: only finishes the cases it has
    -- retired: has none left
    state text NOT NULL CHECK (state IN ('new', 'open', 'closed', 'draining', 'retired')),
    PRIMARY KEY (agent, release)
);
-- One release is the current one.
CREATE UNIQUE INDEX IF NOT EXISTS current_release ON releases (agent)
    WHERE state IN ('open', 'closed');
"""


def open_pool(url: str) -> Pool:
    pool = ConnectionPool(
        url,
        connection_class=Connection[DictRow],
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        min_size=1,
        max_size=10,
        open=True,
    )
    pool.wait(timeout=30)
    return pool


def create_tables(pool: Pool) -> None:
    with pool.connection() as db, db.transaction():
        # Two processes that start together must not create the tables at the same time.
        db.execute("SELECT pg_advisory_xact_lock(hashtext('agent-tables'))")
        db.execute(TABLES, prepare=False)
