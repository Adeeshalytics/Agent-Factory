"""Takes a raw file into the transactions table. History and live events both come this way."""

import io
import logging
from datetime import UTC, datetime
from typing import Protocol

from minio import Minio

from context_store.checks import Checked, check
from context_store.lineage import Lineage
from context_store.settings import Settings
from context_store.tables import Db

log = logging.getLogger(__name__)


class Files(Protocol):
    def save(self, name: str, content: bytes) -> None: ...

    def read(self, name: str) -> bytes: ...


class Storage:
    """Raw files as they arrived, in anything that speaks S3."""

    def __init__(self, settings: Settings) -> None:
        self._bucket = settings.bucket
        self._client = Minio(
            settings.storage,
            access_key=settings.storage_user,
            secret_key=settings.storage_password,
            secure=False,
        )

    def prepare(self) -> None:
        if not self._client.bucket_exists(self._bucket):
            self._client.make_bucket(self._bucket)

    def save(self, name: str, content: bytes) -> None:
        self._client.put_object(self._bucket, name, io.BytesIO(content), len(content))

    def read(self, name: str) -> bytes:
        answer = self._client.get_object(self._bucket, name)
        try:
            return bytes(answer.read())
        finally:
            answer.close()
            answer.release_conn()


def load(db: Db, files: Files, lineage: Lineage, name: str, content: bytes) -> str:
    """Save a raw file and use its good rows. Gives the status of the batch.

    The same file again changes nothing, so whoever is not sure can repeat this.
    """
    files.save(name, content)
    before = db.execute("SELECT status FROM batches WHERE id = %s", [name]).fetchone()
    if before is not None:
        return str(before["status"])
    checked = _check(content)
    status = "stopped" if checked.is_stopped else "loaded"
    with lineage.run(*_trail(name)) as run_id, db.transaction():
        db.execute(
            "INSERT INTO batches (id, status, good, bad, held_at, run_id) VALUES"
            " (%s, %s, %s, %s, CASE WHEN %s THEN (SELECT up_to FROM progress) END, %s)",
            [name, status, len(checked.good), len(checked.bad), checked.is_stopped, run_id],
        )
        with db.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO quarantine (batch, line, reason, content) VALUES (%s, %s, %s, %s)",
                # PostgreSQL cannot store this one character. The raw file still has it.
                [(name, n, why, text.replace("\0", "")) for n, why, text in checked.bad],
            )
        if not checked.is_stopped:
            _use(db, name, checked)
    if checked.bad:
        log.warning("%s: %d rows are bad, and the batch is %s", name, len(checked.bad), status)
    return status


def settle(db: Db, files: Files, lineage: Lineage, name: str, accept: bool) -> bool:
    """Use the good rows of a stopped batch after all, or none of it. False if it is not stopped."""
    checked = _check(files.read(name)) if accept else Checked([], [])
    with lineage.run(*_trail(name)) as run_id, db.transaction():
        found = db.execute(
            "UPDATE batches SET status = %s, run_id = %s WHERE id = %s AND status = 'stopped'"
            " RETURNING id",
            ["loaded" if accept else "dropped", run_id, name],
        ).fetchone()
        if found:
            _use(db, name, checked)
    return found is not None


def _check(content: bytes) -> Checked:
    return check(content.decode("utf-8", errors="replace").splitlines(), datetime.now(UTC))


def _trail(name: str) -> tuple[str, dict[str, str | None], dict[str, str | None]]:
    """The job with what it reads and writes.

    A folder of raw files is one dataset, and each file a version of it. Every folder has a job of
    its own, because Marquez only draws what the last run of a job has read.
    """
    folder, _, _ = name.rpartition("/")
    job = "check_" + folder.replace("/", "_")
    return job, {f"raw/{folder}": name}, {"transactions": None, "quarantine": None}


def _use(db: Db, name: str, checked: Checked) -> None:
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO transactions (id, customer_id, amount, country, device_id, occurred_at,"
            " batch) VALUES (%(id)s, %(customer_id)s, %(amount)s, %(country)s, %(device_id)s,"
            # An event can arrive twice.
            " %(occurred_at)s, %(batch)s) ON CONFLICT (id) DO NOTHING",
            [{**row, "batch": name} for row in checked.good],
        )
