"""One university's facts as entities, attributes and relationships, in SQLite.

Every row names the page it came from and quotes the words that say it, and
`Graph.check` refuses a quote that is not on that page. So an answer built from
this graph can always be cited, and a parser cannot add a fact of its own.
"""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import astuple, dataclass, field
from pathlib import Path

from engine.contracts.documents import CleanDocument

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE entities (
    university_id TEXT NOT NULL,
    id            TEXT NOT NULL,  -- "<type>:<slug on the site>"
    type          TEXT NOT NULL,
    name          TEXT NOT NULL COLLATE NOCASE,
    source_url    TEXT NOT NULL,
    quote         TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (university_id, id)
);
CREATE TABLE attributes (
    university_id TEXT NOT NULL,
    entity_id     TEXT NOT NULL,
    key           TEXT NOT NULL,
    value         TEXT NOT NULL COLLATE NOCASE,
    source_url    TEXT NOT NULL,
    quote         TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (university_id, entity_id, key),
    FOREIGN KEY (university_id, entity_id) REFERENCES entities (university_id, id)
);
-- Both ends share one university_id, so a link can never cross universities.
CREATE TABLE relationships (
    university_id TEXT NOT NULL,
    subject_id    TEXT NOT NULL,
    relation      TEXT NOT NULL,
    object_id     TEXT NOT NULL,
    source_url    TEXT NOT NULL,
    quote         TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (university_id, subject_id, relation, object_id),
    FOREIGN KEY (university_id, subject_id) REFERENCES entities (university_id, id),
    FOREIGN KEY (university_id, object_id) REFERENCES entities (university_id, id)
);
CREATE INDEX entities_by_name ON entities (university_id, name);
CREATE INDEX attributes_by_value ON attributes (university_id, key, value);
CREATE INDEX relationships_by_object ON relationships (university_id, object_id, relation);
"""


@dataclass(frozen=True)
class Source:
    """The page a fact came from, and the words on it that say so."""

    url: str
    quote: str
    fetched_at: str


@dataclass
class Graph:
    university_id: str
    entities: dict[str, tuple[str, str, Source]] = field(default_factory=dict)
    attributes: dict[tuple[str, str], tuple[str, Source]] = field(default_factory=dict)
    relationships: dict[tuple[str, str, str], Source] = field(default_factory=dict)

    def add_entity(self, id: str, name: str, source: Source) -> None:
        if id in self.entities:
            raise ValueError(f"two entities share the id {id}")
        self.entities[id] = (id.split(":", 1)[0], name, source)

    def add_attribute(self, entity_id: str, key: str, value: str, source: Source) -> None:
        self.attributes[entity_id, key] = (value, source)

    def relate(self, subject_id: str, relation: str, object_id: str, source: Source) -> None:
        self.relationships[subject_id, relation, object_id] = source

    def check(self, documents: Iterable[CleanDocument]) -> list[str]:
        """Everything wrong with the graph; an empty list means it can be saved."""
        # A long list is split over several documents that share one address.
        pages = defaultdict(list)
        for doc in documents:
            if doc.university_id == self.university_id:
                pages[doc.canonical_url].append(doc.text)
        sources = [
            *((id, source) for id, (_, _, source) in self.entities.items()),
            *((" ".join(key), source) for key, (_, source) in self.attributes.items()),
            *((" ".join(key), source) for key, source in self.relationships.items()),
        ]
        problems = []
        for fact, source in sources:
            if source.url not in pages:
                problems.append(f"{fact}: {source.url} is not a page of {self.university_id}")
            elif not source.quote.strip() or not any(
                source.quote in text for text in pages[source.url]
            ):
                problems.append(f"{fact}: quote is not on {source.url}")
        ends = {id for id, _ in self.attributes}
        ends |= {end for subject, _, object in self.relationships for end in (subject, object)}
        return problems + [f"{id}: no such entity" for id in sorted(ends - self.entities.keys())]

    def counts(self) -> dict[str, dict[str, int]]:
        return {
            "entities": dict(
                sorted(Counter(kind for kind, _, _ in self.entities.values()).items())
            ),
            "attributes": dict(sorted(Counter(key for _, key in self.attributes).items())),
            "relationships": dict(sorted(Counter(r for _, r, _ in self.relationships).items())),
        }

    def save(self, path: Path) -> None:
        """Write a new database, replacing the old one only once it is complete."""
        partial = path.with_name(path.name + ".partial")
        partial.unlink(missing_ok=True)
        uni = self.university_id
        db = sqlite3.connect(partial)
        try:
            db.executescript(SCHEMA)
            with db:
                db.executemany(
                    "INSERT INTO entities VALUES (?,?,?,?,?,?,?)",
                    [
                        (uni, id, t, n, *astuple(s))
                        for id, (t, n, s) in sorted(self.entities.items())
                    ],
                )
                db.executemany(
                    "INSERT INTO attributes VALUES (?,?,?,?,?,?,?)",
                    [(uni, *k, v, *astuple(s)) for k, (v, s) in sorted(self.attributes.items())],
                )
                db.executemany(
                    "INSERT INTO relationships VALUES (?,?,?,?,?,?,?)",
                    [(uni, *k, *astuple(s)) for k, s in sorted(self.relationships.items())],
                )
        finally:
            db.close()
        partial.replace(path)
