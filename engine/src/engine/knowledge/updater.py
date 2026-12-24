"""Keep one site's search index in step with its crawls.

`engine index` builds an index from one documents.jsonl. This keeps a single
index per site, `data/index/<site>/live/`, matching the newest capture of every
page across all crawls, and does only the work a change calls for:

    reading     a page or file is read again only when its content changed
    embedding   a passage is sent to the embedding provider only if its text is new
    uploading   only passages that differ are written to Qdrant

It never leaves readers with half an index. Each update writes a complete new
generation beside the old one and then switches `current.json` to it:

    live/current.json        which generation is in use
    live/gen-<time>/         documents, chunks, vectors: the master copy
    live/cache.db            what was read and embedded, so it is not paid for twice
    live/report.json         what the last update did
    live/withheld.json       private files found so far, and those a person released

Qdrant, when used, is a copy of the generation and can be refilled from it.

TEAM B OWNS THIS FILE.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import numpy as np

from engine.contracts.documents import Chunk, CleanDocument, make_doc_id
from engine.contracts.jsonio import read_json, read_jsonl, write_json, write_jsonl
from engine.crawler import versions
from engine.crawler.discover import discover
from engine.crawler.frontier import canonicalize
from engine.knowledge import private
from engine.knowledge.chunking import chunk_document
from engine.knowledge.documents import ExtractConfig, extract_documents
from engine.knowledge.embedding import build_embedder
from engine.knowledge.indexer import IndexConfig
from engine.knowledge.store import (
    IndexMeta,
    NumpyStore,
    QdrantStore,
    _point_id,
    build_store,
    drop_collection,
    resolve_index,
    save_index_meta,
)

log = logging.getLogger(__name__)

# Raise this when files are read in a new way: every page is then read again.
READER = "2"

# More of the index than this disappearing at once is more likely a broken site
# or a "down for maintenance" page than a real clear-out.
MAX_LOSS = 0.2
MIN_LOSS = 5
# Generations kept, the one in use included. A reader may still have the one
# before open.
KEEP_GENERATIONS = 2
EMBED_AT_ONCE = 96

_FILE_TYPES = {
    ".pdf": "pdf",
    ".doc": "word",
    ".docx": "word",
    ".xls": "excel",
    ".xlsx": "excel",
    ".ppt": "powerpoint",
    ".pptx": "powerpoint",
}


@dataclass
class Update:
    """What one update did. Lists hold addresses."""

    generation: str = ""
    documents: int = 0
    passages: int = 0
    embedded: int = 0
    new: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    # Could not be read. The text from before, if any, is still in use.
    unreadable: list[str] = field(default_factory=list)
    # Would have been removed, but too much would have gone at once.
    held: list[str] = field(default_factory=list)
    # Kept out because of the personal data in them.
    withheld: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        return (
            f"{len(self.new)} new, {len(self.changed)} changed, {len(self.removed)} removed "
            f"of {self.documents} documents, {self.embedded} passages embedded"
            + (f", {len(self.withheld)} private files withheld" if self.withheld else "")
        )

    @property
    def warning(self) -> str:
        parts = []
        if self.held:
            parts.append(
                f"{len(self.held)} documents vanished from the site at once and were kept; "
                "if that is right, run refresh with --allow-removals"
            )
        if self.unreadable:
            parts.append(f"{len(self.unreadable)} pages or files could not be read")
        return "; ".join(parts)


class _Cache:
    """Results worth keeping between updates, including one that did not finish."""

    def __init__(self, path: Path):
        self._db = sqlite3.connect(path, timeout=30)
        # Otherwise deleted text stays readable in the file.
        self._db.execute("PRAGMA secure_delete = ON")
        self._db.execute("CREATE TABLE IF NOT EXISTS docs (key TEXT PRIMARY KEY, body TEXT)")
        self._db.execute("CREATE TABLE IF NOT EXISTS vectors (key TEXT PRIMARY KEY, body BLOB)")
        self._used: dict[str, set[str]] = {"docs": set(), "vectors": set()}

    def close(self) -> None:
        self._db.close()

    def _get(self, table: str, key: str):
        self._used[table].add(key)
        row = self._db.execute(f"SELECT body FROM {table} WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def doc(self, key: str) -> dict | None:
        body = self._get("docs", key)
        return json.loads(body) if body else None

    def put_doc(self, key: str, body: dict) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO docs VALUES (?, ?)", (key, json.dumps(body, default=str))
            )

    def forget_doc(self, key: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM docs WHERE key = ?", (key,))

    def vector(self, key: str) -> np.ndarray | None:
        body = self._get("vectors", key)
        return np.frombuffer(body, dtype=np.float32) if body else None

    def put_vectors(self, rows: dict[str, np.ndarray]) -> None:
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO vectors VALUES (?, ?)",
                [(key, row.astype(np.float32).tobytes()) for key, row in rows.items()],
            )

    def forget_unused(self) -> None:
        """Drop what this update did not need, so the file does not grow for ever."""
        with self._db:
            for table, used in self._used.items():
                keys = {key for (key,) in self._db.execute(f"SELECT key FROM {table}")}
                self._db.executemany(
                    f"DELETE FROM {table} WHERE key = ?", [(key,) for key in keys - used]
                )


def _hash(*parts) -> str:
    payload = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()


def _save_json(path: Path, payload) -> None:
    """Write a file whole or not at all: a half-written one would stop every update."""
    write_json(path.with_name(path.name + ".new"), payload)
    os.replace(path.with_name(path.name + ".new"), path)


class _Unreadable(Exception):
    pass


# ── reading captures ───────────────────────────────────────────────────────
def _file_type(content_path: str) -> str:
    return _FILE_TYPES.get(Path(content_path).suffix.lower(), "html")


def _read(capture: Path, version: versions.Version, extract: ExtractConfig) -> CleanDocument | None:
    """Turn one capture into text. None when it holds too little to be useful."""

    if not capture.is_file():
        raise _Unreadable(f"{capture} is missing")

    with tempfile.TemporaryDirectory() as folder:
        # A run of one page, whose content is where the crawl saved it.
        row = {**version.record, "content_path": str(capture.resolve())}
        write_jsonl(Path(folder) / "pages.jsonl", [row])
        failures: list[str] = []
        out = extract_documents(folder, replace(extract, save_tables=False), failures=failures)
        docs = list(read_jsonl(out, factory=CleanDocument.from_dict))

    if failures:
        raise _Unreadable(f"{version.url} could not be read, see the log")

    return docs[0] if docs else None


def _finish(doc: CleanDocument, url: str, version: versions.Version, site: str) -> CleanDocument:
    """Label a document, and say which version of the page it is."""

    crawl_meta = version.record.get("meta") or {}
    doc.doc_id = make_doc_id(url)
    doc.canonical_url = url
    doc.source_url = version.url or url
    doc.fetched_at = version.last_seen
    doc.html_path = f"{version.last_run_id}/{version.content_path}"
    doc.assets = []
    # Not the rest of the crawl's notes: they differ on every run.
    doc.meta = {key: value for key, value in doc.meta.items() if key not in crawl_meta}
    doc.meta.update(
        version=version.number,
        version_date=version.first_seen,
        version_run_id=version.first_run_id,
    )
    doc.university_id = site
    doc.file_type = _file_type(version.content_path)
    return doc


def _page_says(run_dir: Path, url: str, record: dict, cache: _Cache) -> tuple[str, dict]:
    """A page's title and main heading, and what it says about each file it links to."""

    meta = record.get("meta") or {}
    if "heading" in meta:
        return str(meta["heading"] or ""), meta.get("document_labels") or {}

    # From a crawl that did not record them yet, so they are read from the page.
    content = run_dir / str(record.get("content_path") or "")
    key = _hash("says", url, meta.get("content_sha256") or str(content))
    says = cache.doc(key)
    if says is None:
        try:
            html = content.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            log.warning("Could not read %s: %s", content, exc)
            return "", {}
        found = discover(html, str(record.get("url") or url))
        says = {"heading": found.heading, "labels": found.document_labels}
        cache.put_doc(key, says)
    return says["heading"], says["labels"]


def _labels(site_dir: Path, cache: _Cache) -> tuple[dict[str, str], set[str]]:
    """What links have ever called each file, and the files that NOC pages link to.

    Every crawl counts: a notice scrolls off the page that named it, and the same
    file may be linked elsewhere as just "Details". A page's own heading is kept
    apart from its links: its menu links to ordinary files too. Only labels that
    mention an NOC, or are on such a page, are returned.
    """

    labels: dict[str, set[str]] = {}
    listed: set[str] = set()

    for run_dir, url, record in versions.all_captures(site_dir):
        if private.is_noc_listing(str(record.get("parent_url") or "")):
            listed.add(url)

        links = record.get("document_links") or []
        if not links:
            continue

        address = str(record.get("url") or url)
        heading, said = _page_says(run_dir, url, record, cache)
        listing = private.is_noc_listing(url) or private.names_noc(heading)
        for link in links:
            label = str(said.get(link) or "")
            if not listing and not private.names_noc(label):
                continue
            try:
                file = canonicalize(urljoin(address, link))
            except ValueError:
                continue
            labels.setdefault(file, set()).add(label)
            if listing:
                listed.add(file)

    return {url: " | ".join(sorted(said)) for url, said in labels.items()}, listed


class _Withheld:
    """Every private file and page found, and those a person has released.

    A file is known by its content, not its address: it may be published twice,
    and an address may get a different file. So a file once found stays out, even
    when what the site said about it is gone. A page speaks for itself and is
    judged anew each time. It is known by its address: many pages may show the
    same "under maintenance" text, and they must not all go with one of them.
    """

    def __init__(self, path: Path):
        self._path = path
        self._saved = read_json(path) if path.is_file() else {}
        self._released: dict[str, str] = self._saved.get("released") or {}
        found = self._saved.get("withheld") or {}
        if self._saved.get("rules") != private.RULES:
            found = {}
        self._found: dict[str, str] = {
            key: url
            for key, url in found.items()
            if key != url and key not in self._released
        }

    @staticmethod
    def _key(url: str, version: versions.Version) -> str:
        return version.fingerprint if version.is_file else url

    def has(self, url: str, version: versions.Version) -> bool:
        return self._key(url, version) in self._found

    def released(self, url: str, version: versions.Version) -> bool:
        return self._key(url, version) in self._released

    def add(self, url: str, version: versions.Version) -> None:
        self._found.setdefault(self._key(url, version), url)

    def save(self) -> None:
        now = {"rules": private.RULES, "withheld": self._found, "released": self._released}
        if now != self._saved and (self._found or self._saved):
            _save_json(self._path, now)


@dataclass
class _Corpus:
    docs: dict[str, CleanDocument]
    unreadable: list[str]
    withheld: list[str]
    # Left out because someone decided so, not because the site changed.
    excluded: set[str]


def _read_site(
    site_dir: Path,
    config: IndexConfig,
    extract: ExtractConfig,
    file_types: list[str],
    in_scope: Callable[[str], bool],
    previous: dict[str, CleanDocument],
    withheld: _Withheld,
    cache: _Cache,
    rebuild: bool,
) -> _Corpus:
    captures = versions.latest(site_dir)
    _suspected, removed = versions.removals(site_dir)
    labels, listed = _labels(site_dir, cache)
    corpus = _Corpus({}, [], [], set())
    keys: dict[str, str] = {}

    def is_private(text: str, url: str, version: versions.Version) -> bool:
        if withheld.released(url, version):
            return False
        if version.is_file:
            label = f"{labels.get(url, '')} | {private.url_words(url)}"
            return private.is_private(text, label, listed=url in listed)
        # A page's menu may well say "NOC", so only its heading and address count,
        # unless the text itself gives somebody's details.
        run_dir = site_dir / version.last_run_id
        heading, _said = _page_says(run_dir, url, version.record, cache)
        below = private.is_below_noc_listing(url)
        if below or private.names_noc(heading):
            return private.is_private(text, heading, listed=below, scan=False)
        return private.has_details(text)

    for url, version in sorted(captures.items()):
        if (file_types and _file_type(version.content_path) not in file_types) or not in_scope(url):
            corpus.excluded.add(url)
            continue
        if withheld.has(url, version) or url in removed:
            continue

        keys[url] = key = _hash(
            "doc", READER, url, version.fingerprint, version.content_path.rsplit(".", 1)[-1],
            asdict(extract), private.RULES,
        )
        known = None if rebuild else cache.doc(key)

        if known is None:
            try:
                doc = _read(site_dir / version.last_run_id / version.content_path, version, extract)
            except Exception as exc:
                # Kept as it was, and tried again next time.
                log.warning("Could not read %s: %s", url, exc)
                corpus.unreadable.append(url)
                old = previous.get(url)
                if old and is_private(old.text, url, version):
                    withheld.add(url, version)
                elif old:
                    corpus.docs[url] = old
                continue
        else:
            doc = CleanDocument.from_dict(known["doc"]) if known["doc"] else None

        # Judged every time, because the site may have said more about it since.
        if doc and is_private(doc.text, url, version):
            withheld.add(url, version)
            continue

        if known is None:
            cache.put_doc(key, {"doc": asdict(doc) if doc else None})
        if doc:
            corpus.docs[url] = _finish(doc, url, version, config.site)

    # Now that all are known: the same file may have come by under another name.
    for url, version in captures.items():
        if withheld.has(url, version) and url not in corpus.excluded:
            corpus.withheld.append(url)
            corpus.docs.pop(url, None)
            if url in keys:
                cache.forget_doc(keys[url])

    withheld.save()
    corpus.withheld.sort()
    corpus.excluded.update(corpus.withheld)
    return corpus


def _drop_repeats(docs: dict[str, CleanDocument]) -> dict[str, CleanDocument]:
    """Of several addresses with the same text, keep the shortest."""

    kept: dict[str, CleanDocument] = {}
    seen: set[str] = set()
    for url in sorted(docs, key=lambda url: (len(url), url)):
        if docs[url].content_hash not in seen:
            seen.add(docs[url].content_hash)
            kept[url] = docs[url]
    return dict(sorted(kept.items()))


# ── vectors ────────────────────────────────────────────────────────────────
def _embed(chunks: list[Chunk], embedder, embedder_id: str, cache: _Cache) -> tuple:
    """One vector per chunk, asking the provider only for text it has not seen."""

    keys = [_hash("vector", embedder_id, chunk.text) for chunk in chunks]
    found = {key: cache.vector(key) for key in keys}
    todo = {
        key: chunk.text for key, chunk in zip(keys, chunks) if found[key] is None
    }

    waiting = list(todo)
    for start in range(0, len(waiting), EMBED_AT_ONCE):
        batch = waiting[start : start + EMBED_AT_ONCE]
        rows = np.asarray(embedder.embed([todo[key] for key in batch]), dtype=np.float32)
        if rows.shape != (len(batch), embedder.dimensions) or not np.isfinite(rows).all():
            raise ValueError(f"the embedding provider returned {rows.shape} for {len(batch)} texts")
        # Saved batch by batch: an update that stops here does not pay again.
        cache.put_vectors(dict(zip(batch, rows)))
        found.update(zip(batch, rows))

    return np.stack([found[key] for key in keys]), len(todo)


def _sync_remote(
    store: QdrantStore,
    chunks: list[Chunk],
    vectors: np.ndarray,
    published: dict[str, dict],
    everything: bool,
) -> set[str]:
    """Upload what differs. Returns the points to delete once nobody needs them."""

    there = store.point_ids()
    wanted = {_point_id(chunk.chunk_id) for chunk in chunks}
    rows = [
        row
        for row, chunk in enumerate(chunks)
        if everything
        or published.get(chunk.chunk_id) != asdict(chunk)
        or _point_id(chunk.chunk_id) not in there
    ]
    if rows:
        store.add([chunks[row] for row in rows], vectors[rows])
    return there - wanted


# ── the update ─────────────────────────────────────────────────────────────
def live_dir(data_root: str | Path, site: str) -> Path:
    return Path(data_root) / "index" / site / "live"


def update_index(
    settings: dict,
    extract: ExtractConfig | None = None,
    data_root: str | Path = "data",
    in_scope: Callable[[str], bool] = lambda url: True,
    rebuild: bool = False,
    allow_removals: bool = False,
) -> Update:
    """Bring a site's live index in line with what its crawls have captured.

    `settings` is the content of configs/index.<site>.yaml. `rebuild` reads every
    capture again, for when the reading code itself has changed; passages whose
    text stays the same are still not embedded again.

    The caller makes sure no crawl or other update of the site is running.
    """

    config = IndexConfig.from_dict(settings)
    if not config.site.strip():
        raise ValueError("Index config has an empty `site`")

    folder = live_dir(data_root, config.site)
    folder.mkdir(parents=True, exist_ok=True)

    with closing(_Cache(folder / "cache.db")) as cache:
        update = _update(
            folder, config, settings, extract or ExtractConfig(), Path(data_root), in_scope,
            rebuild, allow_removals, cache,
        )
        cache.forget_unused()

    _save_json(folder / "report.json", update)
    log.info("%s: %s", config.site, update.summary)
    return update


def _update(
    folder: Path,
    config: IndexConfig,
    settings: dict,
    extract: ExtractConfig,
    data_root: Path,
    in_scope: Callable[[str], bool],
    rebuild: bool,
    allow_removals: bool,
    cache: _Cache,
) -> Update:
    current = resolve_index(folder)
    has_current = current != folder
    previous: dict[str, CleanDocument] = {}
    published: dict[str, dict] = {}
    if has_current:
        previous = {
            doc.canonical_url: doc
            for doc in read_jsonl(current / "documents.jsonl", factory=CleanDocument.from_dict)
        }
        published = {
            chunk.chunk_id: asdict(chunk)
            for chunk in read_jsonl(current / "chunks.jsonl", factory=Chunk.from_dict)
        }

    # Which documents should be in the index?
    corpus = _read_site(
        data_root / "sites" / config.site,
        config,
        extract,
        list(settings.get("file_types") or []),
        in_scope,
        previous,
        _Withheld(folder / "withheld.json"),
        cache,
        rebuild,
    )
    docs = _drop_repeats(corpus.docs)
    update = Update(unreadable=corpus.unreadable, withheld=corpus.withheld)

    _purge(folder, current, set(corpus.withheld))

    # A page that only moved has lost nothing: its text is there under the new address.
    texts = {doc.content_hash for doc in docs.values()}
    lost = sorted(
        url
        for url in previous.keys() - docs.keys() - corpus.excluded
        if previous[url].content_hash not in texts
    )
    if len(lost) > max(MIN_LOSS, MAX_LOSS * len(previous)) and not allow_removals:
        update.held = lost
        docs = dict(sorted({**docs, **{url: previous[url] for url in lost}}.items()))

    if not docs:
        raise ValueError(f"no readable page or file has been captured for {config.site}")

    chunks = [chunk for doc in docs.values() for chunk in chunk_document(doc, config.chunk)]
    for chunk in chunks:
        chunk.university_id = config.site

    update.documents, update.passages = len(docs), len(chunks)
    update.new = sorted(docs.keys() - previous.keys())
    update.removed = sorted(previous.keys() - docs.keys())
    update.changed = sorted(
        url
        for url in docs.keys() & previous.keys()
        if docs[url].content_hash != previous[url].content_hash
    )

    # A keyword-only index has no vectors and needs no provider.
    sparse_only = settings.get("retrieval_mode") == "sparse"
    backend = "none" if sparse_only else config.backend or "numpy"
    embedder_id = f"{config.embedding_provider}|{config.embedding_model}"
    collection = ""
    if backend == "qdrant":
        # Its own collection, so it never mixes with one `engine index` filled. A
        # new model gets a new one: its vectors cannot be compared with the old.
        name = config.collection or config.site
        collection = f"{name}-live-{_hash(embedder_id)[:6]}"

    identity = _hash(settings, asdict(config.chunk), backend, collection)
    old_meta = read_json(current / "index_meta.json") if has_current else {}
    same = (
        [asdict(chunk) for chunk in chunks] == list(published.values())
        and old_meta.get("config", {}).get("identity") == identity
    )
    # Set before Qdrant is touched and cleared after. If it is there now, an
    # earlier update stopped half-way and the collection cannot be trusted.
    unfinished = folder / "unfinished"

    # The Qdrant collections this folder has filled and not deleted yet.
    record = folder / "collections.json"
    ours = set(read_json(record)["collections"]) if record.is_file() else set()

    embedder = vectors = store = None
    if not sparse_only and (rebuild or not same or backend == "qdrant"):
        embedder = build_embedder(
            provider=config.embedding_provider,
            model=config.embedding_model,
            dimensions=config.dimensions,
        )

    if backend == "qdrant":
        store = build_store(
            backend="qdrant", dimensions=embedder.dimensions, collection=collection
        )
        there = store.point_ids()
        if there and collection not in ours and not rebuild:
            raise ValueError(
                f"Qdrant collection {collection!r} already has data that this folder did "
                "not put there. If no other machine uses it, run refresh with --rebuild"
            )
        same = same and not unfinished.exists()
        same = same and there == {_point_id(chunk_id) for chunk_id in published}

    if same and not rebuild:
        update.generation = current.name
        _keep_vectors(chunks, embedder_id, sparse_only, cache)
        _drop_collections(record, ours, collection)
        return update

    if not sparse_only:
        vectors, update.embedded = _embed(chunks, embedder, embedder_id, cache)

    # Write the whole generation, then switch to it.
    now = datetime.now(timezone.utc)
    update.generation = f"gen-{now:%Y%m%dT%H%M%S%fZ}"
    building = folder / ".building"
    shutil.rmtree(building, ignore_errors=True)
    building.mkdir()
    write_jsonl(building / "documents.jsonl", docs.values())
    if sparse_only:
        write_jsonl(building / "chunks.jsonl", chunks)
    else:
        master = NumpyStore()
        master.add(chunks, vectors)
        master.save(building)
    save_index_meta(
        building,
        IndexMeta(
            index_id=f"{config.site}-{update.generation}",
            site=config.site,
            embedder="" if sparse_only else embedder.name,
            dimensions=0 if sparse_only else embedder.dimensions,
            chunk_count=len(chunks),
            doc_count=len(docs),
            built_at=now.isoformat(),
            source_documents=str(folder / update.generation / "documents.jsonl"),
            # The file's own settings too: the retriever reads some of them here.
            config={**asdict(config), **settings, "identity": identity},
            backend=backend,
            collection=collection,
        ),
    )

    stale: set[str] = set()
    if store is not None:
        everything = rebuild or unfinished.exists() or old_meta.get("collection") != collection
        unfinished.touch()
        ours.add(collection)
        _save_json(record, {"collections": sorted(ours)})
        stale = _sync_remote(store, chunks, vectors, published, everything)

    building.rename(folder / update.generation)
    pointer = folder / "current.json.new"
    write_json(pointer, {"generation": update.generation})
    os.replace(pointer, folder / "current.json")

    if store is not None:
        # Only now: until the switch, readers were still being sent to them.
        store.delete(stale)
        unfinished.unlink(missing_ok=True)

    _drop_collections(record, ours, collection)
    _purge(folder, folder / update.generation, set(corpus.withheld))

    for old in sorted(folder.glob("gen-*"))[:-KEEP_GENERATIONS]:
        shutil.rmtree(old, ignore_errors=True)

    return update


def _purge(folder: Path, current: Path, withheld: set[str]) -> None:
    """Delete the generations not in use that hold text now known to be private."""
    for old in folder.glob("gen-*"):
        if old != current and withheld & {
            row["canonical_url"] for row in read_jsonl(old / "documents.jsonl")
        }:
            shutil.rmtree(old, ignore_errors=True)


def _drop_collections(record: Path, ours: set[str], current: str) -> None:
    """Delete collections of earlier settings. Tried again next time if that fails."""
    for collection in sorted(ours - {current}):
        try:
            drop_collection(collection)
        except Exception as exc:
            log.warning("Could not delete the old Qdrant collection %s: %s", collection, exc)
            continue
        ours.discard(collection)
        _save_json(record, {"collections": sorted(ours)})


def _keep_vectors(chunks: list[Chunk], embedder_id: str, sparse_only: bool, cache: _Cache) -> None:
    """Mark the vectors in use, so that they are not cleared out as unused."""
    if not sparse_only:
        for chunk in chunks:
            cache.vector(_hash("vector", embedder_id, chunk.text))
