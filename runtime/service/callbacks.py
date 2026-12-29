"""Tells clients that a case has changed. The router does this for every release.

A release writes the event in the same transaction as the change. It is delivered at least once,
so a receiver has to ignore an event id that it has seen.
"""

import hashlib
import hmac
import json
import logging
import threading
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

from runtime.service.problems import Refused
from runtime.service.store import Pool

log = logging.getLogger(__name__)

# Seconds before the next try. After the last one, a person has to look.
DELAYS = (5, 30, 120, 600, 3600)

# How long the answer to an Idempotency-Key is kept.
KEEP_KEYS = "1 day"


def signature(secret: str, body: bytes, at: int) -> str:
    """The time is signed too, so an old message cannot be sent again as a new one."""
    signed = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={at},v1={signed}"


class Callbacks:
    def __init__(
        self, pool: Pool, agent: str, http: httpx.Client, delays: Sequence[float] = DELAYS
    ) -> None:
        self._pool = pool
        self._agent = agent
        self._http = http
        self._delays = delays

    def register(self, client: str, url: str, secret: str) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
            raise Refused(422, "the address must be a full http or https URL without a password")
        with self._pool.connection() as db:
            db.execute(
                "INSERT INTO callbacks (agent, client, url, secret) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (agent, client)"
                " DO UPDATE SET url = excluded.url, secret = excluded.secret",
                [self._agent, client, url, secret],
            )

    def remove(self, client: str) -> None:
        with self._pool.connection() as db:
            db.execute(
                "DELETE FROM callbacks WHERE agent = %s AND client = %s", [self._agent, client]
            )

    def deliver(self) -> bool:
        """Send the event that is due longest. False if there is none."""
        with self._pool.connection() as db:
            # Nobody else tries it for a minute. If this process dies, somebody does after that.
            event = db.execute(
                "UPDATE callback_outbox SET attempts = attempts + 1,"
                " next_try = now() + interval '1 minute' WHERE id = ("
                "  SELECT id FROM callback_outbox WHERE agent = %s AND next_try <= now()"
                "  ORDER BY next_try, id LIMIT 1 FOR UPDATE SKIP LOCKED)"
                " RETURNING id, client, event, attempts",
                [self._agent],
            ).fetchone()
            if event is None:
                return False
            to = db.execute(
                "SELECT url, secret FROM callbacks WHERE agent = %s AND client = %s",
                [self._agent, event["client"]],
            ).fetchone()
        problem = self._send(to["url"], to["secret"], event["event"]) if to else "no address"
        with self._pool.connection() as db:
            if problem is None:
                db.execute("DELETE FROM callback_outbox WHERE id = %s", [event["id"]])
                return True
            log.warning("callback %s to %s failed: %s", event["id"], event["client"], problem)
            tried = event["attempts"]
            wait = self._delays[tried - 1] if to and tried <= len(self._delays) else None
            db.execute(
                "UPDATE callback_outbox SET reason = %s,"
                " next_try = now() + make_interval(secs => %s) WHERE id = %s",
                [problem, wait, event["id"]],
            )
        return True

    def _send(self, url: str, secret: str, event: dict[str, Any]) -> str | None:
        """What went wrong, if anything did."""
        body = json.dumps(event, separators=(",", ":")).encode()
        headers = {
            "Content-Type": "application/json",
            "Agent-Signature": signature(secret, body, int(time.time())),
        }
        try:
            # A redirect could lead to an address that nobody registered.
            answer = self._http.post(url, content=body, headers=headers, follow_redirects=False)
        except httpx.HTTPError as error:
            return type(error).__name__
        return None if answer.is_success else f"HTTP {answer.status_code}"

    def dead(self) -> list[dict[str, Any]]:
        """Events that nobody tries to deliver any more."""
        with self._pool.connection() as db:
            return db.execute(
                "SELECT 'callback-' || id AS id, 'callback' AS kind, client,"
                " event ->> 'case' AS \"case\", reason FROM callback_outbox"
                " WHERE agent = %s AND next_try IS NULL ORDER BY callback_outbox.id",
                [self._agent],
            ).fetchall()

    def replay(self, event: str) -> None:
        with self._pool.connection() as db:
            found = db.execute(
                "UPDATE callback_outbox SET attempts = 0, next_try = now(), reason = NULL"
                " WHERE agent = %s AND 'callback-' || id = %s AND next_try IS NULL RETURNING id",
                [self._agent, event],
            ).fetchone()
        if found is None:
            raise Refused(404, "there is no such dead letter")

    def deliver_until(self, stopping: threading.Event) -> None:
        tidy_at = 0.0
        while not stopping.is_set():
            try:
                if time.monotonic() >= tidy_at:
                    tidy_at = time.monotonic() + 3600
                    self._forget_keys()
                if self.deliver():
                    continue
            except Exception:
                log.exception("callbacks cannot be sent at the moment")
            stopping.wait(1)

    def _forget_keys(self) -> None:
        with self._pool.connection() as db:
            db.execute(
                "DELETE FROM idempotency_keys"
                " WHERE agent = %s AND created_at < now() - %s::interval",
                [self._agent, KEEP_KEYS],
            )
