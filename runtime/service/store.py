"""The tables that all releases of an agent and its router share.

Releases of different ages use them at the same time, so a later version may only add to them.
"""

import hashlib
import time
from typing import LiteralString

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import Connection
from psycopg.errors import DeadlockDetected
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

-- Added with the production API. Releases from before it leave these columns empty.
ALTER TABLE cases
    -- Who started the case.
    ADD COLUMN IF NOT EXISTS client text,
    ADD COLUMN IF NOT EXISTS cancel_requested boolean NOT NULL DEFAULT false,
    -- The kind of error a failed case stopped with.
    ADD COLUMN IF NOT EXISTS reason text,
    ADD COLUMN IF NOT EXISTS result jsonb;
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_constraint WHERE conrelid = 'cases'::regclass
        AND conname = 'cases_status_check' AND pg_get_constraintdef(oid) LIKE '%cancelled%'
    ) THEN
        ALTER TABLE cases DROP CONSTRAINT IF EXISTS cases_status_check;
        ALTER TABLE cases ADD CONSTRAINT cases_status_check
            CHECK (status IN ('running', 'paused', 'failed', 'finished', 'cancelled'));
    END IF;
END $$;
-- Scopes and rate limit of the release, for the router.
ALTER TABLE releases ADD COLUMN IF NOT EXISTS api jsonb;
-- Work that was accepted and is not done yet. A case has one job at most.
CREATE TABLE IF NOT EXISTS jobs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    agent text NOT NULL,
    case_id text NOT NULL,
    release text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('start', 'answer', 'retry')),
    input jsonb,
    -- Where the case stood when the job was accepted. Empty for a new case.
    checkpoint text,
    trace text,
    UNIQUE (agent, case_id)
);
-- Added with crash recovery.
ALTER TABLE jobs
    -- The worker that has the job, for people who look at the table.
    ADD COLUMN IF NOT EXISTS owner text,
    -- After this moment, another worker may take the job. Empty if nobody has had it.
    ADD COLUMN IF NOT EXISTS lease_until timestamptz,
    ADD COLUMN IF NOT EXISTS attempts int NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS idempotency_keys (
    agent text NOT NULL,
    client text NOT NULL,
    key text NOT NULL,
    content text NOT NULL,
    -- Not jsonb, which would give the fields back in another order.
    answer json,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent, client, key)
);
-- Where to tell a client about its cases. Only an administrator can set it.
CREATE TABLE IF NOT EXISTS callbacks (
    agent text NOT NULL,
    client text NOT NULL,
    url text NOT NULL,
    secret text NOT NULL,
    PRIMARY KEY (agent, client)
);
CREATE TABLE IF NOT EXISTS callback_outbox (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    agent text NOT NULL,
    client text NOT NULL,
    event jsonb NOT NULL,
    attempts int NOT NULL DEFAULT 0,
    -- Empty once nobody tries any more.
    next_try timestamptz DEFAULT now(),
    reason text
);
CREATE INDEX IF NOT EXISTS due_callbacks ON callback_outbox (agent, next_try);
-- Added with the context store: what a case knew each time the model was asked.
CREATE TABLE IF NOT EXISTS context_snapshots (
    agent text NOT NULL,
    case_id text NOT NULL,
    step text NOT NULL,
    -- Tells the rounds of a loop apart. A step that runs again after a crash has the same number.
    number int NOT NULL,
    release text NOT NULL,
    snapshot jsonb NOT NULL,
    PRIMARY KEY (agent, case_id, number, step)
);
-- Added with the guardrails.
ALTER TABLE cases ADD COLUMN IF NOT EXISTS tokens bigint NOT NULL DEFAULT 0;
-- Who answered which question, and what they were shown. Every write is checked against it.
CREATE TABLE IF NOT EXISTS approvals (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    agent text NOT NULL,
    case_id text NOT NULL,
    step text NOT NULL,
    answer text NOT NULL,
    client text NOT NULL,
    release text NOT NULL,
    shown jsonb NOT NULL,
    at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS approvals_of_case ON approvals (agent, case_id);
-- The write that an approval was used for. The same one may be repeated, another may not.
CREATE TABLE IF NOT EXISTS approved_writes (
    approval bigint NOT NULL REFERENCES approvals,
    tool text NOT NULL,
    place text NOT NULL,
    key text NOT NULL,
    PRIMARY KEY (approval, tool, place)
);
CREATE TABLE IF NOT EXISTS audit_events (
    agent text NOT NULL,
    number bigint NOT NULL,
    -- The text that was hashed. As jsonb it could come back in another form.
    event text NOT NULL,
    hash text NOT NULL,
    case_id text GENERATED ALWAYS AS (event::jsonb ->> 'case') STORED,
    PRIMARY KEY (agent, number)
);
CREATE INDEX IF NOT EXISTS audit_events_of_case ON audit_events (agent, case_id);
CREATE OR REPLACE FUNCTION refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
    RAISE EXCEPTION 'rows of % can only be added', TG_TABLE_NAME;
END $$;
CREATE OR REPLACE TRIGGER only_add BEFORE UPDATE OR DELETE OR TRUNCATE ON approvals
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
CREATE OR REPLACE TRIGGER only_add BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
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
    """Bring the tables up to date, unless this version of them was here before.

    Changing a table waits for everybody who uses it, and a worker that starts again after a crash
    must not hold up the others.
    """
    version = hashlib.sha256(TABLES.encode()).hexdigest()
    for attempt in range(5):
        try:
            with pool.connection() as db, db.transaction():
                # Two processes that start together must not create the tables at the same time.
                db.execute("SELECT pg_advisory_xact_lock(hashtext('agent-tables'))")
                db.execute("CREATE TABLE IF NOT EXISTS table_versions (version text PRIMARY KEY)")
                is_new = db.execute(
                    "INSERT INTO table_versions VALUES (%s) ON CONFLICT DO NOTHING RETURNING *",
                    [version],
                ).fetchone()
                if is_new:
                    db.execute(TABLES, prepare=False)
            return
        except DeadlockDetected:
            # A release that is at work needed the same tables in another order.
            if attempt == 4:
                raise


def create_checkpoint_tables(pool: Pool, saver: PostgresSaver) -> None:
    """LangGraph's own set-up fails if two processes run it at the same time."""
    lock: LiteralString = "(hashtext('agent-checkpoint-tables'))"
    with pool.connection() as db:
        # Asking again and again, because its set-up also waits for everybody who waits in a query.
        while not _is_true(db, "SELECT pg_try_advisory_lock" + lock + " AS yes"):
            time.sleep(0.2)
        try:
            saver.setup()
        finally:
            db.execute("SELECT pg_advisory_unlock" + lock)


def _is_true(db: Connection[DictRow], question: LiteralString) -> bool:
    row = db.execute(question).fetchone()
    return bool(row and row["yes"])
