"""Takes policy documents in, passage by passage, and says who may read them."""

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from context_store.models import Models
from context_store.tables import Db

# Every program that can sign in, instead of one.
EVERYONE = "*"
# In words. Longer passages would be cut off by the models, and are harder to cite.
LONGEST = 250


class DocumentError(ValueError):
    pass


@dataclass(frozen=True)
class Passage:
    # What a citation names: the document and the section.
    id: str
    section: str
    text: str

    @property
    def version(self) -> str:
        return "sha256:" + hashlib.sha256(f"{self.section}\n{self.text}".encode()).hexdigest()


@dataclass(frozen=True)
class Document:
    name: str
    title: str
    passages: list[Passage]


def split(name: str, text: str) -> Document:
    """One passage for each section, or several if a section is long."""
    title = ""
    sections: list[tuple[str, list[str]]] = []
    for line in text.lstrip("\ufeff").splitlines():
        if line.startswith("# ") and not title:
            title = line[2:].strip()
        elif line.startswith("## "):
            sections.append((line[3:].strip(), []))
        elif sections:
            sections[-1][1].append(line)
        elif line.strip():
            sections.append((title, [line]))
    if not title:
        raise DocumentError(f"{name} does not begin with a title: # Title")
    passages: list[Passage] = []
    for section, lines in sections:
        for part in _parts("\n".join(lines)):
            wanted = f"{name}/{_slug(section)}"
            taken = sum(p.id == wanted or p.id.startswith(f"{wanted}--") for p in passages)
            passages.append(Passage(f"{wanted}--{taken + 1}" if taken else wanted, section, part))
    if not passages:
        raise DocumentError(f"{name} has no text")
    return Document(name, title, passages)


def import_folder(db: Db, models: Models, collection: str, folder: Path) -> list[str]:
    """Make a collection equal to a folder of Markdown files. Gives the documents that are new.

    Nobody can read a new document until somebody grants it. A changed one keeps its readers.
    """
    found = [split(path.stem, path.read_text("utf-8")) for path in sorted(folder.glob("*.md"))]
    if not found:
        # A wrong path must not empty the collection.
        raise DocumentError(f"there are no .md files in {folder}")
    vectors = {
        document.name: models.embed(
            [f"{document.title}. {p.section}. {p.text}" for p in document.passages]
        )
        for document in found
    }
    with db.transaction():
        before = {
            row["name"]
            for row in db.execute(
                "SELECT name FROM documents WHERE collection = %s", [collection]
            ).fetchall()
        }
        db.execute(
            "DELETE FROM documents WHERE collection = %s AND name <> ALL (%s)",
            [collection, [document.name for document in found]],
        )
        for document in found:
            _save(db, collection, document, vectors[document.name])
    return [document.name for document in found if document.name not in before]


def _save(db: Db, collection: str, document: Document, vectors: list[list[float]]) -> None:
    db.execute(
        "INSERT INTO documents (collection, name, title) VALUES (%s, %s, %s)"
        " ON CONFLICT (collection, name) DO UPDATE SET title = excluded.title, imported_at = now()",
        [collection, document.name, document.title],
    )
    db.execute(
        "DELETE FROM passages WHERE collection = %s AND document = %s", [collection, document.name]
    )
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO passages (collection, document, id, title, section, text, version,"
            " meaning) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)",
            [
                (collection, document.name, p.id, document.title, p.section, p.text, p.version,
                 str(vector))
                for p, vector in zip(document.passages, vectors, strict=True)
            ],
        )  # fmt: skip


def grant(db: Db, collection: str, document: str, reader: str) -> bool:
    """False if there is no such document."""
    done = db.execute(
        "INSERT INTO document_access (collection, document, reader)"
        " SELECT collection, name, %s FROM documents WHERE collection = %s AND name = %s"
        " ON CONFLICT (collection, document, reader) DO UPDATE SET reader = excluded.reader",
        [reader, collection, document],
    )
    return done.rowcount == 1


def revoke(db: Db, collection: str, document: str, reader: str) -> bool:
    """Counts from the next search on. False if the reader had no access of its own."""
    done = db.execute(
        "DELETE FROM document_access WHERE collection = %s AND document = %s AND reader = %s",
        [collection, document, reader],
    )
    return done.rowcount == 1


def _parts(text: str) -> Iterator[str]:
    part: list[str] = []
    for paragraph in re.split(r"\n\s*\n", text.strip()):
        words = paragraph.split()
        while words:
            room = LONGEST - len(" ".join(part).split())
            if part and len(words) > room:
                yield "\n\n".join(part)
                part = []
                continue
            part.append(" ".join(words[:room]))
            words = words[room:]
    if part:
        yield "\n\n".join(part)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "section"
