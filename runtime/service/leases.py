"""A worker holds a job for a short time and has to keep renewing it.

A worker that seems dead may only have been slow. By the time it wakes up, another one may have
taken the case further, and an old checkpoint written now would count as the latest. So every write
of a worker checks, in the same transaction, that nobody has taken its job over.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import Cursor
from psycopg.rows import DictRow


class LeaseLost(Exception):
    """Another worker has taken the job over. Whatever this one found out no longer counts."""


@dataclass(frozen=True)
class Lease:
    job: int
    # Goes up each time a worker takes the job, so an earlier holder is recognised.
    attempt: int

    def check(self, cursor: Cursor[DictRow]) -> None:
        """Until the transaction ends, nobody can take the job over."""
        cursor.execute(
            "SELECT id FROM jobs WHERE id = %s AND attempts = %s FOR SHARE",
            [self.job, self.attempt],
        )
        if cursor.fetchone() is None:
            raise LeaseLost(f"job {self.job} was taken over after attempt {self.attempt}")


# LangGraph passes the context on to the threads that save checkpoints.
_held: ContextVar[Lease | None] = ContextVar("lease", default=None)


def held() -> Lease | None:
    """The lease of the worker that this runs for."""
    return _held.get()


@contextmanager
def holding(lease: Lease) -> Iterator[None]:
    before = _held.set(lease)
    try:
        yield
    finally:
        _held.reset(before)


class LeasedSaver(PostgresSaver):
    """Saves nothing for a worker that has lost its job."""

    @contextmanager
    def _cursor(self, *, pipeline: bool = False) -> Iterator[Cursor[DictRow]]:
        lease = _held.get()
        if lease is None:
            with super()._cursor(pipeline=pipeline) as cursor:
                yield cursor
            return
        with super()._cursor() as cursor, cursor.connection.transaction():
            lease.check(cursor)
            yield cursor
