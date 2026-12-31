"""python -m context_store <command>

serve                 answer agents
work                  read, check and calculate until stopped
seed                  load a made-up history that ends now
pay                   send a live payment: pay <customer> <amount> [country] [device]
ready                 exit with 0 once there are features to hand out
batches               list the batches that are stopped, and why
accept, drop          use the good rows of a stopped batch, or none of it
"""

import logging
import os
import signal
import sys
import threading
import time
from datetime import UTC, datetime
from uuid import uuid4

from psycopg.errors import OperationalError

from context_store import data, stream, tables
from context_store.compute import compute
from context_store.lineage import Lineage
from context_store.load import Storage, load, settle
from context_store.settings import Settings

log = logging.getLogger("context_store")


def serve(settings: Settings) -> None:
    import uvicorn

    from context_store.api import create_app
    from context_store.online import Online

    host = os.environ.get("HOST", "127.0.0.1")
    uvicorn.run(create_app(Online(settings)), host=host, port=8000)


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


def main(command: str = "", *given: str) -> None:
    settings = Settings()
    if command == "work":
        stopping = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        work(settings, stopping)
    elif command in ("accept", "drop") and len(given) == 1:
        decide(settings, given[0], command == "accept")
    elif command == "pay" and 2 <= len(given) <= 4:
        pay(settings, *given)
    elif command in ("serve", "seed", "ready", "batches") and not given:
        {"serve": serve, "seed": seed, "ready": ready, "batches": batches}[command](settings)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main(*sys.argv[1:])
