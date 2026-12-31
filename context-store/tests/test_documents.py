"""Import, access and search, with stand-ins for the two models."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from context_store import tables
from context_store.documents import (
    EVERYONE,
    LONGEST,
    DocumentError,
    grant,
    import_folder,
    revoke,
    split,
)
from context_store.models import SIZE
from context_store.search import search
from context_store.tables import Db
from tests.test_features import SERVER

TOPICS = [("crypto", "coin"), ("gift", "voucher"), ("mule", "launder")]


class Topics:
    """Knows a few topics by either of two words, so meaning and words can be told apart."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text.lower()) for text in texts]

    def embed_question(self, text: str) -> list[float]:
        return self._vector(text.lower())

    def rank(self, question: str, texts: list[str]) -> list[float]:
        wanted = self._vector(question.lower())
        found = self.embed(texts)
        return [sum(a * b for a, b in zip(wanted, each, strict=True)) for each in found]

    def _vector(self, text: str) -> list[float]:
        found = [float(any(word in text for word in words)) for words in TOPICS]
        return [*found, 0.1, *[0.0] * (SIZE - len(TOPICS) - 1)]


@pytest.fixture
def db() -> Iterator[Db]:
    name = f"context_test_{uuid4().hex[:8]}"
    url = make_conninfo(SERVER, dbname=name)
    tables.create_database(url)
    try:
        with tables.connect(url) as db:
            tables.create_tables(db)
            yield db
    finally:
        with psycopg.connect(SERVER, autocommit=True) as server:
            server.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / "open.md").write_text(
        "# Payments\n\n## Exchanges\nCrypto is a warning sign.\n\n## Cards\nGift cards are too.\n"
    )
    (tmp_path / "secret.md").write_text("# Secrets\n\n## Mules\nA mule empties the account.\n")
    return tmp_path


def ids(db: Db, question: str, reader: str = "bank", top: int = 5) -> list[str]:
    found = search(db, Topics(), "policy", question, reader, top)
    assert found is not None
    return [each["id"] for each in found]


def test_a_section_is_a_passage() -> None:
    text = "# Title\nBefore.\n\n## One & two\nFirst\nline.\n\n## Empty\n\n## One  two\nAgain.\n"
    found = split("doc", text)
    assert found.title == "Title"
    assert [(p.id, p.section, p.text) for p in found.passages] == [
        ("doc/title", "Title", "Before."),
        ("doc/one-two", "One & two", "First line."),
        ("doc/one-two--2", "One  two", "Again."),
    ]


def test_a_long_section_is_split_and_loses_nothing() -> None:
    words = [f"w{n}" for n in range(LONGEST * 2 + 10)]
    text = "# T\n## S\nshort one\n\n" + " ".join(words)
    passages = split("doc", text).passages
    assert [p.id for p in passages] == ["doc/s", "doc/s--2", "doc/s--3", "doc/s--4"]
    assert " ".join(p.text for p in passages).split() == ["short", "one", *words]
    assert all(len(p.text.split()) <= LONGEST for p in passages)


@pytest.mark.parametrize("text", ["", "no title", "# Only a title"])
def test_a_file_that_is_no_document_is_refused(text: str) -> None:
    with pytest.raises(DocumentError):
        split("doc", text)


def test_nobody_reads_a_new_document_until_it_is_granted(db: Db, folder: Path) -> None:
    assert import_folder(db, Topics(), "policy", folder) == ["open", "secret"]
    assert ids(db, "crypto") == []
    assert grant(db, "policy", "open", EVERYONE)
    assert ids(db, "crypto", reader="")[0] == "open/exchanges"
    assert not grant(db, "policy", "nothing", "bank")


def test_what_somebody_may_not_read_does_not_show_in_any_way(db: Db, folder: Path) -> None:
    import_folder(db, Topics(), "policy", folder)
    grant(db, "policy", "open", EVERYONE)
    without = search(db, Topics(), "policy", "mule", "other", 5)
    grant(db, "policy", "secret", "bank")

    assert ids(db, "mule")[0] == "secret/mules"
    # Not even as a gap: another reader gets exactly what they got before.
    assert search(db, Topics(), "policy", "mule", "other", 5) == without
    assert len(ids(db, "mule", reader="other", top=2)) == 2


def test_revoked_access_counts_from_the_next_search(db: Db, folder: Path) -> None:
    import_folder(db, Topics(), "policy", folder)
    grant(db, "policy", "secret", "bank")
    assert ids(db, "mule") == ["secret/mules"]
    assert revoke(db, "policy", "secret", "bank")
    assert ids(db, "mule") == []
    assert not revoke(db, "policy", "secret", "bank")


def test_words_and_meaning_both_find_something(db: Db, folder: Path) -> None:
    import_folder(db, Topics(), "policy", folder)
    grant(db, "policy", "open", EVERYONE)
    # "coin" is in no passage, and nobody taught the stand-in what "empties" or "sign" mean.
    assert ids(db, "coin", top=1) == ["open/exchanges"]
    assert ids(db, "voucher", top=1) == ["open/cards"]
    assert "open/exchanges" in ids(db, "signs")
    # Characters that mean something in a query, and nothing to look for.
    assert ids(db, "it's a | b & !c:* <-> 'crypto'", top=1) == ["open/exchanges"]
    assert ids(db, "   ") == []
    assert len(ids(db, "the of")) == 2


def test_an_import_makes_the_collection_equal_to_the_folder(db: Db, folder: Path) -> None:
    import_folder(db, Topics(), "policy", folder)
    for name in ("open", "secret"):
        grant(db, "policy", name, "bank")
    before = {p["id"]: p["version"] for p in search_all(db)}
    (folder / "open.md").write_text("# Payments\n\n## Exchanges\nCrypto is fine.\n")
    (folder / "secret.md").unlink()

    assert import_folder(db, Topics(), "policy", folder) == []
    [left] = search_all(db)
    assert (left["id"], left["text"]) == ("open/exchanges", "Crypto is fine.")
    assert left["version"] != before["open/exchanges"]

    # Whoever could read a removed document cannot read a later one of the same name.
    (folder / "secret.md").write_text("# Secrets\n\n## Mules\nNew.\n")
    assert import_folder(db, Topics(), "policy", folder) == ["secret"]
    assert ids(db, "mule") == ["open/exchanges"]


def search_all(db: Db) -> list[dict[str, Any]]:
    return search(db, Topics(), "policy", "crypto gift mule", "bank", 20) or []


def test_a_wrong_folder_empties_nothing(db: Db, folder: Path, tmp_path: Path) -> None:
    import_folder(db, Topics(), "policy", folder)
    with pytest.raises(DocumentError, match="no .md files"):
        import_folder(db, Topics(), "policy", tmp_path / "elsewhere")
    assert search(db, Topics(), "other", "crypto", "bank", 5) is None
    assert db.execute("SELECT count(*) AS n FROM documents").fetchone() == {"n": 2}
