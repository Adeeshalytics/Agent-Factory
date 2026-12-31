"""Finds the passages that answer a question, among those that somebody may read."""

from typing import Any

from context_store.documents import EVERYONE
from context_store.models import Models
from context_store.tables import Db

# How many passages each way of searching hands on, and how many are ranked in the end.
CANDIDATES = 20

# "allowed" comes first and everything after it only sees that. So a passage that the reader may
# not see has no influence on the result, not even by taking a place in it. PostgreSQL works out
# "allowed" once, because it is used more than once, and compares every vector in it. An index on
# the vectors would be faster, but it looks for neighbours before it knows who is asking.
SEARCH = """
WITH allowed AS MATERIALIZED (
    SELECT p.* FROM passages p
    WHERE p.collection = %(collection)s AND EXISTS (
        SELECT FROM document_access a
        WHERE a.collection = p.collection AND a.document = p.document
        AND a.reader IN (%(reader)s, %(everyone)s)
    )
), asked AS (
    -- Any of the words, because hardly a passage has them all.
    SELECT string_agg(quote_literal(lexeme), ' | ')::tsquery AS words
    FROM unnest(to_tsvector('english', %(question)s))
), by_words AS (
    SELECT id, row_number() OVER (ORDER BY ts_rank_cd(allowed.words, asked.words) DESC, id)
    AS place FROM allowed, asked WHERE allowed.words @@ asked.words ORDER BY place LIMIT %(most)s
), by_meaning AS (
    SELECT id, row_number() OVER (ORDER BY meaning <=> %(vector)s::vector, id) AS place
    FROM allowed ORDER BY place LIMIT %(most)s
)
SELECT id, document, title, section, text, version FROM allowed
LEFT JOIN by_words USING (id) LEFT JOIN by_meaning USING (id)
WHERE by_words.place IS NOT NULL OR by_meaning.place IS NOT NULL
-- Reciprocal rank fusion: places can be added up, while the two scores have nothing in common.
ORDER BY coalesce(1.0 / (60 + by_words.place), 0) + coalesce(1.0 / (60 + by_meaning.place), 0)
DESC, id LIMIT %(most)s
"""


def search(
    db: Db, models: Models, collection: str, question: str, reader: str, top: int
) -> list[dict[str, Any]] | None:
    """The best passages first, or None if there is no such collection."""
    known = db.execute("SELECT FROM documents WHERE collection = %s LIMIT 1", [collection])
    if known.fetchone() is None:
        return None
    if not question.strip():
        return []
    found = db.execute(
        SEARCH,
        {
            "collection": collection,
            "reader": reader,
            "everyone": EVERYONE,
            "question": question,
            "vector": str(models.embed_question(question)),
            "most": CANDIDATES,
        },
    ).fetchall()
    scores = models.rank(question, [f"{row['section']}. {row['text']}" for row in found])
    ranked = sorted(zip(scores, found, strict=True), key=lambda pair: (-pair[0], pair[1]["id"]))
    return [row for _, row in ranked[:top]]
