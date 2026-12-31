"""How far the stream says it has read, with a Kafka that does what the test wants."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from confluent_kafka import OFFSET_INVALID, KafkaException, TopicPartition

from context_store.features import FEATURES
from context_store.settings import Settings
from context_store.stream import Stream

LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


class Message:
    def __init__(self, offset: int, text: bytes) -> None:
        self._offset, self._text = offset, text

    def offset(self) -> int:
        return self._offset

    def value(self) -> bytes:
        return self._text

    def error(self) -> None:
        return None

    def timestamp(self) -> tuple[int, int]:
        return 1, int((LONG_AGO + timedelta(minutes=self._offset)).timestamp() * 1000)


class Kafka:
    def __init__(self, *texts: bytes, at_once: int = 500) -> None:
        self.log = [Message(n, text) for n, text in enumerate(texts)]
        self.at_once = at_once
        self.saved = OFFSET_INVALID
        self.at = 0
        self.is_up = True

    def get_watermark_offsets(self, *_: Any, **__: Any) -> tuple[int, int]:
        if not self.is_up:
            raise KafkaException("away")
        return 0, len(self.log)

    def committed(self, places: Any, **_: Any) -> list[TopicPartition]:
        return [TopicPartition("t", 0, self.saved)]

    def assign(self, places: list[TopicPartition]) -> None:
        self.at = places[0].offset

    def consume(self, *_: Any, **__: Any) -> list[Message]:
        found = self.log[self.at : self.at + self.at_once]
        self.at += len(found)
        return found

    def commit(self, offsets: list[TopicPartition], **_: Any) -> None:
        self.saved = offsets[0].offset


def stream(kafka: Kafka) -> Stream:
    made = Stream(Settings())
    made._consumer = kafka
    return made


def just_now(at: datetime) -> bool:
    return timedelta(0) <= datetime.now(UTC) - at < timedelta(seconds=30)


def test_with_everything_read_it_is_complete_up_to_now() -> None:
    files: dict[str, bytes] = {}
    events = stream(Kafka(b'{"a":\n1}', b"b"))
    assert just_now(events.read(files.__setitem__))
    # One event is one line, or the lines in the quarantine would be wrong.
    assert list(files.values()) == [b'{"a": 1}\nb\n']
    assert just_now(events.read(files.__setitem__))
    assert len(files) == 1


def test_while_it_is_behind_it_is_complete_up_to_the_last_event_it_read() -> None:
    events = stream(Kafka(b"a", b"b", b"c", at_once=2))
    assert events.read(lambda *_: None) == LONG_AGO + timedelta(minutes=1)
    assert just_now(events.read(lambda *_: None))


def test_silence_is_not_taken_for_a_quiet_day() -> None:
    kafka = Kafka(b"a", at_once=0)
    with pytest.raises(TimeoutError):
        stream(kafka).read(lambda *_: None)
    kafka.is_up = False
    with pytest.raises(KafkaException):
        stream(kafka).read(lambda *_: None)


def test_what_was_not_saved_is_read_again() -> None:
    kafka = Kafka(b"a", b"b")

    def fail(*_: Any) -> None:
        raise OSError("the storage is full")

    with pytest.raises(OSError):
        stream(kafka).read(fail)
    names: list[str] = []
    stream(kafka).read(lambda name, _: names.append(name))
    stream(kafka).read(lambda name, _: names.append(name))
    assert len(names) == 1


def test_only_the_same_events_get_the_same_name() -> None:
    names: list[str] = []
    # Kafka lost its data and counts from zero again.
    for kafka in (Kafka(b"a"), Kafka(b"a"), Kafka(b"b")):
        stream(kafka).read(lambda name, _: names.append(name))
    assert names[0] == names[1] != names[2]


def test_the_fraud_agent_was_built_for_these_features() -> None:
    """After a change here, run forge fetch-features and raise the version of the agent."""
    saved = Path(__file__).parents[2] / "agents" / "fraud-triage" / "features.json"
    assert json.loads(saved.read_text("utf-8"))["features"] == [f.described() for f in FEATURES]


def test_when_kafka_lost_its_data_new_events_are_not_skipped() -> None:
    kafka = Kafka(b"a", b"b", b"c")
    events = stream(kafka)
    events.read(lambda *_: None)
    kafka.log = [Message(0, b"new")]
    contents: list[bytes] = []
    events.read(lambda _, content: contents.append(content))
    # After a restart too, when only the saved place is known.
    kafka.saved = 3
    stream(kafka).read(lambda _, content: contents.append(content))
    assert contents == [b"new\n", b"new\n"]
