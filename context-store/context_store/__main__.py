"""python -m context_store <command>

serve                 answer agents
work                  read, check and calculate until stopped
seed                  load a made-up history that ends now
pay                   send a live payment: pay <customer> <amount> [country] [device]
ready                 exit with 0 once there are features to hand out
batches               list the batches that are stopped, and why
accept, drop          use the good rows of a stopped batch, or none of it
documents             make a collection equal to a folder: documents <collection> <folder>
grant, revoke         say who may read a document: grant <collection>/<document> <reader>
readers               list every document with its readers
"""

import logging
import os
import signal
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from psycopg.errors import OperationalError

from context_store import data, documents, stream, tables
from context_store.compute import compute
from context_store.lineage import Lineage
from context_store.load import Storage, load, settle
from context_store.models import LocalModels
from context_store.settings import Settings

log = logging.getLogger("context_store")

# The made-up policy of the bank, and who may read it at first.
POLICY = "fraud-policy"
READERS = {
    "alert-handling": documents.EVERYONE,
    "customer-contact": documents.EVERYONE,
    "payment-types": documents.EVERYONE,
    "sanctions": documents.EVERYONE,
    "investigation-playbook": "bank",
}


def serve(settings: Settings) -> None:
    import uvicorn

    from context_store.api import create_app
    from context_store.online import Online
    from context_store.search import search
    from context_store.signin import SignIn

    models = LocalModels(settings.models)

    def find(collection: str, question: str, reader: str, top: int) -> Any:
        with tables.connect(settings.database) as db:
            return search(db, models, collection, question, reader, top)

    app = create_app(Online(settings), find, SignIn(settings.issuer, settings.keys_url))
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=8000)


def seed(settings: Settings) -> None:
    now = datetime.now(UTC)
    files = Storage(settings)
    files.prepare()
    name = f"transactions/history/{now:%Y%m%dT%H%M%S}.jsonl"
    with tables.connect(settings.database) as db:
        status = load(db, files, Lineage(settings.lineage), name, data.as_file(data.history(now)))
    print(f"{name} is {status}")


def work(settings: Settings, stopping: threading.Event) -> None:
    from context_store.online import Online

    tables.create_database(settings.database)
    files, lineage = Storage(settings), Lineage(settings.lineage)
    with tables.connect(settings.database) as db:
        # Two at once would calculate everything twice.
        db.execute("SELECT pg_advisory_lock(hashtext('context-store'))")
        tables.create_tables(db)
        files.prepare()
        stream.create_topic(settings)
        online = Online(settings)
        online.prepare()
        if db.execute("SELECT FROM batches LIMIT 1").fetchone() is None:
            seed(settings)
        if db.execute("SELECT FROM documents LIMIT 1").fetchone() is None:
            import_documents(settings, POLICY, f"documents/{POLICY}")
            for name, reader in READERS.items():
                documents.grant(db, POLICY, name, reader)
        events = stream.Stream(settings)
        done: datetime | None = None
        due = 0.0
        while not stopping.is_set():
            try:
                up_to = events.read(lambda name, content: load(db, files, lineage, name, content))
                tables.move_on(db, up_to)
                at = tables.complete_up_to(db)
                if at and at != done and time.monotonic() >= due:
                    compute(db, lineage, at)
                    online.publish(at)
                    done, due = at, time.monotonic() + float(settings.refresh)
            except OperationalError:
                raise  # The connection is gone. Whoever started this starts it again.
            except Exception:
                log.exception("nothing new for now, so the features grow old")
                # Read again from what was saved last.
                events.close()
                events = stream.Stream(settings)
                stopping.wait(2)
            stopping.wait(1)
        events.close()


def pay(settings: Settings, customer: str, amount: str, *more: str) -> None:
    payment = {
        "id": f"live-{uuid4().hex}",
        "customer_id": customer,
        "amount": float(amount),
        "country": more[0] if more else "GB",
        "device_id": more[1] if more[1:] else f"device-{customer.removeprefix('customer-')}-a",
        "occurred_at": datetime.now(UTC).isoformat(),
    }
    stream.send(settings, [payment])
    print(f"sent {payment['id']}")


def ready(settings: Settings) -> None:
    with tables.connect(settings.database) as db:
        if db.execute("SELECT FROM customer_features LIMIT 1").fetchone() is None:
            sys.exit(1)


def batches(settings: Settings) -> None:
    with tables.connect(settings.database) as db:
        rows = db.execute(
            "SELECT id, good, bad, (SELECT string_agg(DISTINCT reason, ', ') FROM quarantine"
            " WHERE batch = id) AS reasons FROM batches WHERE status = 'stopped' ORDER BY id"
        ).fetchall()
    for row in rows:
        print(f"{row['id']}  {row['bad']} bad, {row['good']} good: {row['reasons']}")
    if not rows:
        print("no batch is stopped")


def decide(settings: Settings, name: str, accept: bool) -> None:
    with tables.connect(settings.database) as db:
        if not settle(db, Storage(settings), Lineage(settings.lineage), name, accept):
            sys.exit(f"no stopped batch is called {name}")


def import_documents(settings: Settings, collection: str, folder: str) -> None:
    models = LocalModels(settings.models)
    try:
        with tables.connect(settings.database) as db:
            new = documents.import_folder(db, models, collection, Path(folder))
    except documents.DocumentError as error:
        sys.exit(str(error))
    print(f"{collection} is imported")
    for name in new:
        print(f"nobody can read {name} yet: grant {collection}/{name} <reader>")


def change_access(settings: Settings, command: str, document: str, reader: str) -> None:
    collection, _, name = document.partition("/")
    change = documents.grant if command == "grant" else documents.revoke
    with tables.connect(settings.database) as db:
        if not change(db, collection, name, reader):
            sys.exit(f"nothing changed: there is no {document}, or {reader} had no access to it")
    print(f"{command}: {document} {reader}")


def readers(settings: Settings) -> None:
    with tables.connect(settings.database) as db:
        rows = db.execute(
            "SELECT d.collection, d.name, string_agg(a.reader, ', ' ORDER BY a.reader) AS readers"
            " FROM documents d LEFT JOIN document_access a"
            " ON (a.collection, a.document) = (d.collection, d.name) GROUP BY 1, 2 ORDER BY 1, 2"
        ).fetchall()
    for row in rows:
        print(f"{row['collection']}/{row['name']}: {row['readers'] or 'nobody'}")


def main(command: str = "", *given: str) -> None:
    settings = Settings()
    if command == "work":
        stopping = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        work(settings, stopping)
    elif command in ("accept", "drop") and len(given) == 1:
        decide(settings, given[0], command == "accept")
    elif command == "documents" and len(given) == 2:
        import_documents(settings, *given)
    elif command in ("grant", "revoke") and len(given) == 2:
        change_access(settings, command, *given)
    elif command == "readers" and not given:
        readers(settings)
    elif command == "pay" and 2 <= len(given) <= 4:
        pay(settings, *given)
    elif command in ("serve", "seed", "ready", "batches") and not given:
        {"serve": serve, "seed": seed, "ready": ready, "batches": batches}[command](settings)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main(*sys.argv[1:])
