"""Reads live payments from Kafka, and says how far it has come."""

import hashlib
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from confluent_kafka import OFFSET_INVALID, Consumer, KafkaException, Producer, TopicPartition
from confluent_kafka.admin import AdminClient, NewTopic

from context_store.settings import Settings

log = logging.getLogger(__name__)

# One partition keeps the events in order, so the last one read tells how far everything is.
PARTITION = 0


def create_topic(settings: Settings) -> None:
    admin = AdminClient({"bootstrap.servers": settings.kafka})
    if settings.topic in admin.list_topics(timeout=10).topics:
        return
    for made in admin.create_topics([NewTopic(settings.topic, 1, 1)]).values():
        made.result(timeout=10)


def send(settings: Settings, payments: list[dict[str, Any]]) -> None:
    producer = Producer({"bootstrap.servers": settings.kafka, "enable.idempotence": True})
    for payment in payments:
        producer.produce(settings.topic, json.dumps(payment).encode(), partition=PARTITION)
    if left := producer.flush(10):
        raise TimeoutError(f"{left} payments were not sent")


class Stream:
    """Nothing is lost if this stops anywhere: an event only counts as read once it is saved."""

    def __init__(self, settings: Settings) -> None:
        self._consumer = Consumer(
            {
                "bootstrap.servers": settings.kafka,
                "group.id": "context-store",
                "enable.auto.commit": False,
                "auto.offset.reset": "earliest",
            }
        )
        self._topic = settings.topic
        self._next = -1  # Not known yet.

    def read(self, save: Callable[[str, bytes], object]) -> datetime:
        """Save what has arrived. Gives the moment up to which everything has been read.

        Fails if Kafka cannot be reached, because silence must not look like a quiet day.
        """
        asked = datetime.now(UTC)
        place = TopicPartition(self._topic, PARTITION)
        first, end = self._consumer.get_watermark_offsets(place, timeout=5)
        if self._next < 0:
            [saved] = self._consumer.committed([place], timeout=5)
            self._go_to(first if saved.offset == OFFSET_INVALID else max(saved.offset, first))
        if self._next > end:
            # Waiting for the old place would skip events and still call the features fresh.
            log.warning("Kafka has lost events, so it is read from the beginning")
            self._go_to(first)
        if self._next >= end:
            return asked
        messages = self._consumer.consume(500, timeout=2)
        for message in messages:
            if message.error():
                raise KafkaException(message.error())
        if not messages:
            raise TimeoutError("Kafka has events, but does not hand them over")
        begin, last = messages[0].offset(), messages[-1].offset()
        lines = [(message.value() or b"").replace(b"\n", b" ") for message in messages]
        lines = [line.replace(b"\r", b" ") for line in lines]
        content = b"\n".join(lines) + b"\n"
        # Offsets begin at zero again if Kafka loses its data, so they are not enough for a name.
        mark = hashlib.sha256(content).hexdigest()[:12]
        save(f"transactions/live/{begin:012}-{last:012}-{mark}.jsonl", content)
        self._consumer.commit(
            offsets=[TopicPartition(self._topic, PARTITION, last + 1)], asynchronous=False
        )
        self._next = last + 1
        if self._next >= end:
            return asked
        return datetime.fromtimestamp(messages[-1].timestamp()[1] / 1000, UTC)

    def _go_to(self, offset: int) -> None:
        self._next = offset
        self._consumer.assign([TopicPartition(self._topic, PARTITION, offset)])

    def close(self) -> None:
        self._consumer.close()
