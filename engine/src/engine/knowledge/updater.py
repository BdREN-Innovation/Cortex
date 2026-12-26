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
    live/listed.jsonl        items too old to be downloaded: title, date and address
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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import numpy as np

from engine.contracts.documents import Chunk, CleanDocument, make_doc_id
from engine.contracts.jsonio import flush, read_json, read_jsonl, write_json, write_jsonl
from engine.crawler import versions
from engine.crawler.discover import discover, is_document_url
from engine.crawler.frontier import canonicalize
from engine.crawler.recency import page_number
from engine.knowledge import private
from engine.knowledge.chunking import ChunkConfig, TokenizerUnavailable, chunk_document, relabel
from engine.knowledge.documents import ExtractConfig, extract_documents
from engine.knowledge.embedding import build_embedder
from engine.knowledge.file_names import Named, best, file_names, name_in_address
from engine.knowledge.indexer import IndexConfig
from engine.knowledge.office import LEGACY_OFFICE, find_soffice
from engine.knowledge.parsers import build_parser
from engine.knowledge.pdf import ocr_problem
from engine.knowledge.pictures import forget_pictures
from engine.knowledge.store import (
    LISTED,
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
READER = "4"
# The same for how the names of files are found on the pages that link to them.
FILE_NAMES = "1"
# Raise this when text is cut in a new way: every document is then cut again.
CHUNKER = "4"
# A file that OCR could not read whole is tried again after this long.
RETRY = timedelta(hours=6)

# More of the index than this disappearing at once is more likely a broken site
# or a "down for maintenance" page than a real clear-out.
MAX_LOSS = 0.2
MIN_LOSS = 5
EMBED_AT_ONCE = 96

_FILE_TYPES = {
    ".pdf": "pdf",
    ".doc": "word",
    ".docx": "word",
    ".xls": "excel",
    ".xlsx": "excel",
    ".ppt": "powerpoint",
    ".pptx": "powerpoint",
    ".csv": "excel",  # so that an index of web pages only leaves it out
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
    # Programs this machine lacks that some of the unreadable files need.
    missing: list[str] = field(default_factory=list)
    # The index in use was damaged beyond comparing the new one with it.
    unchecked: bool = False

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
        if self.unchecked:
            parts.append(
                "the index was damaged and was built again; check that nothing is missing, "
                "because there was nothing to compare it with"
            )
        if self.unreadable:
            parts.append(f"{len(self.unreadable)} pages or files could not be read")
        parts.extend(self.missing)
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
    new = path.with_name(path.name + ".new")
    write_json(new, payload)
    flush(new)
    os.replace(new, path)
    flush(path.parent)


def _load_json(path: Path, advice: str) -> dict:
    """What `_save_json` wrote, or {} if there is none."""
    if not path.is_file():
        return {}
    try:
        return read_json(path)
    except ValueError as exc:
        raise ValueError(f"{path} is damaged: {advice}") from exc


def _missing_programs(files: list[str], extract: ExtractConfig) -> list[str]:
    """What to install to read these files: their content paths."""

    missing = []
    suffixes = {Path(file).suffix.lower() for file in files}
    # The built-in reader knows .doc only; the others stay unread with it.
    if suffixes & (LEGACY_OFFICE.keys() if extract.parser else {".doc"}):
        try:
            find_soffice()
        except RuntimeError as exc:
            missing.append(str(exc))
    if ".pdf" in suffixes and not extract.parser and (problem := ocr_problem()):
        missing.append(problem)
    return missing


class _Unreadable(Exception):
    pass


# ── reading captures ───────────────────────────────────────────────────────
def _file_type(content_path: str) -> str:
    return _FILE_TYPES.get(Path(content_path).suffix.lower(), "html")


def _read(
    capture: Path, version: versions.Version, extract: ExtractConfig
) -> tuple[CleanDocument | None, bool]:
    """(the text of one capture, whether it is all there is to read).

    The text is None when it is too little to be useful.
    """

    if not capture.is_file():
        raise _Unreadable(f"{capture} is missing")

    with tempfile.TemporaryDirectory() as folder:
        # A run of one page, whose content is where the crawl saved it.
        row = {**version.record, "content_path": str(capture.resolve())}
        write_jsonl(Path(folder) / "pages.jsonl", [row])
        failures: list[str] = []
        out = extract_documents(folder, replace(extract, save_tables=False), failures=failures)
        docs = list(read_jsonl(out, factory=CleanDocument.from_dict))
        # A parser lists there the pages it could not read, by reason.
        notes = out.with_suffix(".unread.json")
        unread = read_json(notes) if notes.is_file() else []

    if failures:
        raise _Unreadable(f"{version.url} could not be read, see the log")

    # The OCR server was down, say. Any other reason will still be true next time.
    complete = not any("ocr_failed" in note["pages"] for note in unread)
    return (docs[0] if docs else None), complete


def _posted(url: str, record: dict, dates: dict[str, str]) -> str:
    """When a captured item was posted, or "" for a page or file that is not one."""

    meta = record.get("meta") or {}
    if meta.get("published") or not meta.get("dated", True):
        return str(meta.get("published") or "")
    # The crawl did not know it yet. A later one may have found the date, of the
    # item itself or of the notice it is attached to.
    for address in (url, record.get("url"), record.get("parent_url")):
        try:
            if day := dates.get(canonicalize(str(address or ""))):
                return day
        except ValueError:
            continue
    return ""


def _finish(
    doc: CleanDocument, url: str, version: versions.Version, site: str, posted: str
) -> CleanDocument:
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
    if posted:
        doc.meta["published"] = posted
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


def _file_names(
    site_dir: Path, captures: dict[str, versions.Version], removed: set[str], cache: _Cache
) -> dict[str, list[Named]]:
    """What pages have ever called each file. The file is there even if none names it."""

    # Those that only their content type gives away.
    also = {
        url for url, version in captures.items() if version.is_file and not is_document_url(url)
    }
    names: dict[str, list[Named]] = {}
    for run_dir, url, record in versions.all_captures(site_dir):
        content = str(record.get("content_path") or "")
        if content.startswith("docs/"):
            continue
        address = str(record.get("url") or url)
        here = also & versions.linked_from(url, record) if also else set()
        if not here and not record.get("document_links"):
            continue
        digest = (record.get("meta") or {}).get("content_sha256") or f"{run_dir}/{content}"
        key = _hash("names", FILE_NAMES, address, digest, sorted(here))
        found = cache.doc(key)
        if found is None:
            try:
                html = (run_dir / content).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                log.warning("Could not read %s: %s", run_dir / content, exc)
                continue
            found = file_names(html, address, here)
            cache.put_doc(key, found)
        last = captures.get(url)
        current = bool(last) and last.last_run_id == run_dir.name and url not in removed
        for file, said in found.items():
            known = names.setdefault(file, [])
            known += [Named(name, sure, address, current) for sure, name in said]
    return names


def _labels(site_dir: Path, cache: _Cache) -> tuple[dict[str, str], set[str], set[str]]:
    """What links have ever called each file, the files that NOC pages link to, and all they do.

    Every crawl counts: a notice scrolls off the page that named it, and the same
    file may be linked elsewhere as just "Details". A page's own heading is kept
    apart from its links: its menu links to ordinary files too. Only labels that
    mention an NOC, or are on such a page, are returned.
    """

    labels: dict[str, set[str]] = {}
    listed: set[str] = set()
    pages: set[str] = set()

    for run_dir, url, record in versions.all_captures(site_dir):
        if private.is_noc_listing(str(record.get("parent_url") or "")):
            listed.add(url)

        links = record.get("document_links") or []
        if not links and not record.get("links"):
            continue

        address = str(record.get("url") or url)
        heading, said = _page_says(run_dir, url, record, cache)
        listing = private.is_noc_listing(url) or private.names_noc(heading)
        if listing:
            pages |= versions.linked_from(url, record)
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

    return {url: " | ".join(sorted(said)) for url, said in labels.items()}, listed, pages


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
        self._saved = _load_json(
            path,
            "restore it from a backup, or delete it: private files are then found anew, "
            "and files released by hand are withheld again",
        )
        self._released: dict[str, str] = self._saved.get("released") or {}
        found = self._saved.get("withheld") or {}
        if self._saved.get("rules") != private.RULES:
            found = {}
        # What they said, to know it again in a document that is kept from before.
        self._texts: dict[str, str] = self._saved.get("texts") or {}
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

    def add(self, url: str, version: versions.Version, text: str = "") -> None:
        self._found.setdefault(self._key(url, version), url)
        if text and version.is_file:
            self._texts[self._key(url, version)] = self._print(text)

    @staticmethod
    def _print(text: str) -> str:
        """The same for a file that was saved again, whatever that did to its spaces."""
        return _hash("text", " ".join(text.split()))

    def has_text(self, text: str) -> bool:
        text = self._print(text)
        return any(self._texts.get(key) == text for key in self._found)

    def released_text(self, text: str) -> bool:
        text = self._print(text)
        return any(self._texts.get(key) == text for key in self._released)

    def save(self) -> None:
        known = self._found.keys() | self._released.keys()
        now = {
            "rules": private.RULES,
            "withheld": self._found,
            "texts": {key: text for key, text in self._texts.items() if key in known},
            "released": self._released,
        }
        if now != self._saved and (self._found or self._saved):
            _save_json(self._path, now)


class _NothingWithheld(_Withheld):
    """For a site whose index config says `include_private: true`.

    `withheld.json` is left as it is, so taking the setting away withholds the same
    files again, with those released by hand still released.
    """

    def has(self, url: str, version: versions.Version) -> bool:
        return False

    def released(self, url: str, version: versions.Version) -> bool:
        return True

    def has_text(self, text: str) -> bool:
        return False

    def released_text(self, text: str) -> bool:
        return True

    def save(self) -> None:
        pass


@dataclass
class _Corpus:
    docs: dict[str, CleanDocument]
    unreadable: list[str]
    withheld: list[str]
    # Left out because someone decided so, not because the site changed.
    excluded: set[str]
    missing: list[str] = field(default_factory=list)
    # Items that were too old to download.
    listed: list[Chunk] = field(default_factory=list)
    # Whether a document from an earlier update may be used again.
    may_keep: Callable[[str, CleanDocument], bool] = lambda _url, _old: False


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
    labels, listed, noc_links = _labels(site_dir, cache)
    # A name may be the only thing that tells a private file.
    names = _file_names(site_dir, captures, removed, cache)
    for url, found in names.items():
        if noc := sorted({one.name for one in found if private.names_noc(one.name)}):
            labels[url] = " | ".join([*filter(None, [labels.get(url)]), *noc])
    dates = versions.known_dates(site_dir)
    corpus = _Corpus({}, [], [], set())
    withholds = not isinstance(withheld, _NothingWithheld)
    keys: dict[str, str] = {}

    def is_private(text: str, url: str, version: versions.Version) -> bool:
        return not withheld.released(url, version) and judge(text, url, version)

    def may_keep(url: str, old: CleanDocument) -> bool:
        """Whether text from an earlier update may stay, by what is known now."""
        if withheld.has_text(old.text):
            return False
        if withheld.released_text(old.text):
            return True
        version = captures.get(url)
        if version is None:
            return not private.has_details(old.text)
        if withheld.released(url, version):
            return True
        return not judge(old.text, url, version)

    def judge(text: str, url: str, version: versions.Version) -> bool:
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
        if withheld.has(url, version):
            continue
        if url in removed:
            # It may stay for a while if too much went at once, so it is still judged.
            old = previous.get(url)
            if old and is_private(old.text, url, version):
                withheld.add(url, version, old.text)
            continue

        keys[url] = key = _hash(
            "doc", READER, url, version.fingerprint, version.content_path.rsplit(".", 1)[-1],
            asdict(extract), private.RULES,
            # Scans left out for want of an OCR server are read once there is one.
            bool(extract.parser and os.environ.get("OCR_URL")),
        )
        known = None if rebuild else cache.doc(key)
        complete = known is None or "partial" not in known
        if not complete and datetime.now(timezone.utc) - datetime.fromisoformat(
            known["partial"]
        ) >= RETRY:
            known = None

        if known is None:
            try:
                capture = site_dir / version.last_run_id / version.content_path
                doc, complete = _read(capture, version, extract)
            except Exception as exc:
                # Kept as it was, and tried again next time.
                log.warning("Could not read %s: %s", url, exc)
                corpus.unreadable.append(url)
                old = previous.get(url)
                if old and may_keep(url, old):
                    corpus.docs[url] = old
                elif old and old.meta.get("version") == version.number:
                    withheld.add(url, version, old.text)
                elif old:
                    # The new version may be harmless. It is judged once it is read.
                    corpus.withheld.append(url)
                continue
        else:
            doc = CleanDocument.from_dict(known["doc"]) if known["doc"] else None

        # Judged every time, because the site may have said more about it since.
        if doc and is_private(doc.text, url, version):
            if complete or private.has_details(doc.text):
                withheld.add(url, version, doc.text)
            else:
                # Half a text can mislead. It stays out until all of it was read.
                corpus.unreadable.append(url)
                corpus.withheld.append(url)
            continue

        if known is None:
            body = {"doc": asdict(doc) if doc else None}
            if not complete:
                body["partial"] = datetime.now(timezone.utc).isoformat()
            cache.put_doc(key, body)
        if not complete:
            corpus.unreadable.append(url)
            old = previous.get(url)
            if old and (doc is None or old.meta.get("version") == version.number):
                corpus.docs[url] = old  # no worse than what could be read now
                continue
        if doc:
            corpus.docs[url] = _finish(
                doc, url, version, config.site, _posted(url, version.record, dates)
            )

    # Now that all are known: the same file may have come by under another name, or
    # have been saved again, which changes the file but not what it says.
    for url, doc in corpus.docs.items():
        version = captures[url]
        if version.is_file and not withheld.released(url, version):
            if withheld.has_text(doc.text) and doc is not previous.get(url):
                withheld.add(url, version, doc.text)
    for url, version in captures.items():
        if withheld.has(url, version) and url not in corpus.excluded:
            if url not in corpus.withheld:
                corpus.withheld.append(url)
            corpus.docs.pop(url, None)
            if url in keys:
                cache.forget_doc(keys[url])

    # Text kept from before may be private by what the site says now, or be the
    # same as a file withheld under another address.
    for url, old in previous.items():
        if url in corpus.excluded or url in corpus.withheld:
            continue
        kept = corpus.docs.get(url)
        if (kept is None or kept is old) and not may_keep(url, old):
            corpus.docs.pop(url, None)
            corpus.withheld.append(url)

    withheld.save()

    # A list may link an item by another address than the one it was captured under.
    captured_as: dict[str, set[str]] = {}
    for url, version in captures.items():
        for address in (url, canonicalize(version.url or url)):
            captured_as.setdefault(address, set()).add(url)
    settled = {*corpus.docs, *corpus.withheld, *corpus.excluded, *removed}

    for url, item in versions.left_out(site_dir).items():
        file_type = _file_type(urlsplit(url).path)
        if settled & {url, *captured_as.get(url, ())}:
            continue
        if not in_scope(url) or (file_types and file_type not in file_types):
            continue
        if page_number(url)[1] is not None:
            continue  # a further page of a list, not an item
        # Judged by its title alone, which often names a person.
        said = " | ".join([*item["labels"], labels.get(url, ""), private.url_words(url)])
        parent = str(item.get("parent_url") or "")
        noc_list = url in listed or url in noc_links or any(
            map(private.is_noc_listing, (url, parent))
        )
        if withholds and (noc_list or private.names_noc(said)):
            continue
        corpus.listed.append(_listing(url, item, file_type, config.site))

    corpus.missing = _missing_programs(
        [captures[url].content_path for url in corpus.unreadable if url in captures], extract
    )
    corpus.may_keep = may_keep
    # Only now: the checks above tell a document kept from before by its being the same object.
    for url, doc in corpus.docs.items():
        if url in captures and captures[url].is_file:
            name = best(names.get(url, []))
            page = name.page if name else str(captures[url].record.get("parent_url") or "")
            corpus.docs[url] = replace(
                doc,
                title=name.name if name else name_in_address(url),
                section_path=[page] if page else [],
            )
    corpus.withheld.sort()
    corpus.excluded.update(corpus.withheld)
    return corpus


def _listing(url: str, item: dict, file_type: str, site: str) -> Chunk:
    """An item known by its title only, as something that can be searched for."""

    title = item["title"] or private.url_words(url).strip()
    doc_id = make_doc_id(url)
    return Chunk(
        chunk_id=doc_id,
        doc_id=doc_id,
        text=title,
        ordinal=0,
        canonical_url=url,
        title=title,
        university_id=site,
        file_type=file_type,
        published=item["published"],
        meta={
            "url": str(item.get("url") or url),
            "parent_url": str(item.get("parent_url") or ""),
            "tried": item["tried"],
            "not_before": item["not_before"],
        },
    )


def _drop_repeats(docs: dict[str, CleanDocument]) -> dict[str, CleanDocument]:
    """Of several addresses with the same text, keep the shortest.

    It counts as new as the newest of them, and has no date if one of them has none:
    a fee table is not past because a notice once said the same.
    """

    same: dict[str, list[str]] = {}
    for url in sorted(docs, key=lambda url: (len(url), url)):
        same.setdefault(docs[url].content_hash, []).append(url)

    kept: dict[str, CleanDocument] = {}
    for urls in same.values():
        doc = docs[urls[0]]
        days = [str(docs[url].meta.get("published") or "") for url in urls]
        day = max(days) if all(days) else ""
        if day != days[0]:
            meta = {key: value for key, value in doc.meta.items() if key != "published"}
            doc = replace(doc, meta={**meta, "published": day} if day else meta)
        kept[urls[0]] = doc
    return dict(sorted(kept.items()))


# ── vectors ────────────────────────────────────────────────────────────────
def _to_embed(chunk: Chunk, titles: bool) -> str:
    return f"{chunk.title}\n{chunk.text}" if titles else chunk.text


def _embed(
    chunks: list[Chunk], embedder, embedder_id: str, titles: bool, cache: _Cache
) -> tuple[np.ndarray, int]:
    """One vector per chunk, asking the provider only for text it has not seen."""

    texts = [_to_embed(chunk, titles) for chunk in chunks]
    keys = [_hash("vector", embedder_id, text) for text in texts]
    found = {key: cache.vector(key) for key in keys}
    todo = {key: text for key, text in zip(keys, texts) if found[key] is None}

    # Short ones first: texts of like length embed faster together.
    waiting = sorted(todo, key=lambda key: len(todo[key]))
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

    if not isinstance(settings.get("include_private", False), bool):
        raise ValueError("`include_private` in the index config must be true or false")

    folder = live_dir(data_root, config.site)
    folder.mkdir(parents=True, exist_ok=True)

    extract = extract or ExtractConfig()
    # A parser without its keys would fail for every page, and the job still pass.
    build_parser(extract.parser)

    with closing(_Cache(folder / "cache.db")) as cache:
        update = _update(
            folder, config, settings, extract, Path(data_root), in_scope,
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
    current, previous, published, old_meta, damaged = _in_use(folder)

    # Which documents should be in the index?
    corpus = _read_site(
        data_root / "sites" / config.site,
        config,
        extract,
        list(settings.get("file_types") or []),
        in_scope,
        previous,
        (_NothingWithheld if settings.get("include_private") else _Withheld)(
            folder / "withheld.json"
        ),
        cache,
        rebuild,
    )
    docs = _drop_repeats(corpus.docs)
    update = Update(
        unreadable=corpus.unreadable, withheld=corpus.withheld, missing=corpus.missing,
        unchecked=damaged and not previous,
    )

    if not damaged:  # else it may be in use still, and goes once there is a new one
        _purge(folder, current, set(corpus.withheld))
    forget_pictures(data_root, config.site, corpus.withheld)
    write_jsonl(folder / "listed.jsonl.new", corpus.listed)
    os.replace(folder / "listed.jsonl.new", folder / LISTED)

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

    chunking = _hash("chunking", CHUNKER, asdict(config.chunk))
    reusable = not rebuild and old_meta.get("config", {}).get("chunking") == chunking
    docs, chunks, uncut = _cut(
        docs, config.chunk, previous, {} if rebuild else published, reusable, corpus.may_keep
    )
    if uncut and not reusable:
        # Cut in the old way still, so that the next update cuts all of them again.
        chunking = old_meta.get("config", {}).get("chunking") or ""
    update.unreadable = sorted({*update.unreadable, *uncut})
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

    identity = _hash(settings, chunking, backend, collection)
    same = (
        [asdict(chunk) for chunk in chunks] == list(published.values())
        and old_meta.get("config", {}).get("identity") == identity
    )
    # Set before Qdrant is touched and cleared after. If it is there now, an
    # earlier update stopped half-way and the collection cannot be trusted.
    unfinished = folder / "unfinished"

    # The Qdrant collections this folder has filled and not deleted yet.
    record = folder / "collections.json"
    ours = set(
        _load_json(record, "delete it and run refresh with --rebuild").get("collections") or []
    )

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
        if not sparse_only:
            _keep_vectors(chunks, embedder_id, config.embed_titles, cache)
        _drop_collections(record, ours, collection)
        return update

    if not sparse_only:
        vectors, update.embedded = _embed(
            chunks, embedder, embedder_id, config.embed_titles, cache
        )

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
            config={**asdict(config), **settings, "identity": identity, "chunking": chunking},
            backend=backend,
            collection=collection,
        ),
    )

    stale: set[str] = set()
    if store is not None:
        everything = (
            rebuild
            or unfinished.exists()
            or old_meta.get("collection") != collection
            # The same passages, with other vectors.
            or bool(old_meta.get("config", {}).get("embed_titles")) != config.embed_titles
        )
        unfinished.touch()
        ours.add(collection)
        _save_json(record, {"collections": sorted(ours)})
        stale = _sync_remote(store, chunks, vectors, published, everything)

    for path in [*building.iterdir(), building]:
        flush(path)
    building.rename(folder / update.generation)
    pointer = folder / "current.json.new"
    write_json(pointer, {"generation": update.generation})
    flush(pointer)
    flush(folder)
    os.replace(pointer, folder / "current.json")
    flush(folder)

    if store is not None:
        # Only now: until the switch, readers were still being sent to them.
        store.delete(stale)
        unfinished.unlink(missing_ok=True)

    _drop_collections(record, ours, collection)
    _purge(folder, folder / update.generation, set(corpus.withheld))
    forget_pictures(data_root, config.site, corpus.withheld)

    # The one before stays, because a reader may still have it open. Not simply the
    # two latest names: they hold the time, and a clock may be set back.
    for old in folder.glob("gen-*"):
        if old.name not in {update.generation, current.name}:
            shutil.rmtree(old, ignore_errors=True)

    return update


def _in_use(
    folder: Path,
) -> tuple[Path, dict[str, CleanDocument], dict[str, dict], dict, bool]:
    """The generation in use: its folder, documents by address, chunks by id, settings,
    and whether a power cut or a full disk damaged it.

    A damaged one is built again: the captures and the cache are still there. What
    documents can be read, from it or from the one before, are returned even so,
    because a site that emptied at once must still be noticed. A disk that merely
    fails to answer is not damage: that raises, and the job is tried again.
    """

    def documents(generation: Path) -> dict[str, CleanDocument]:
        rows = read_jsonl(generation / "documents.jsonl", factory=CleanDocument.from_dict)
        return {doc.canonical_url: doc for doc in rows}

    broken = (FileNotFoundError, EOFError, ValueError, KeyError, TypeError, AttributeError)
    current = None
    try:
        current = resolve_index(folder)
        if current == folder:
            return folder, {}, {}, {}, False
        previous = documents(current)
        chunks = read_jsonl(current / "chunks.jsonl", factory=Chunk.from_dict)
        published = {chunk.chunk_id: asdict(chunk) for chunk in chunks}
        meta = read_json(current / "index_meta.json")
        if len(published) != meta["chunk_count"] or len(previous) != meta["doc_count"]:
            raise ValueError("some of its rows are gone")
        if meta["dimensions"]:
            vectors = np.load(current / "vectors.npy", mmap_mode="r")
            if len(vectors) != len(published):
                raise ValueError("some of its vectors are gone")
        return current, previous, published, meta, False
    except broken as exc:
        log.error("The index in %s is damaged and is built again: %r", folder, exc)

    others = sorted(folder.glob("gen-*"), key=lambda path: (path == current, path.name))
    for generation in reversed(others):
        try:
            if found := documents(generation):
                return folder, found, {}, {}, True
        except broken:
            continue
    return folder, {}, {}, {}, True


def _cut(
    docs: dict[str, CleanDocument],
    config: ChunkConfig,
    previous: dict[str, CleanDocument],
    published: dict[str, dict],
    reusable: bool,
    may_keep: Callable[[str, CleanDocument], bool],
) -> tuple[dict[str, CleanDocument], list[Chunk], list[str]]:
    """(documents, their chunks, addresses that could not be cut).

    A document with the same text keeps its published chunks. So an update that
    only takes something out needs no tokenizer, and cannot fail for want of one.
    If they were cut in another way (not `reusable`), they serve only until then.
    """
    ready: dict[str, list[Chunk]] = {}
    for body in published.values():
        ready.setdefault(body["doc_id"], []).append(Chunk.from_dict(body))

    # By text too: a page may have moved, or its twin may take its place.
    by_text = {_to_cut(old): ready[old.doc_id] for old in previous.values() if old.doc_id in ready}

    kept: dict[str, CleanDocument] = {}
    chunks: list[Chunk] = []
    uncut: list[str] = []
    problem: TokenizerUnavailable | None = None
    for url, doc in docs.items():
        old = previous.get(url)
        same_text = by_text.get(_to_cut(doc))
        if same_text and reusable:
            cut = relabel(same_text, doc)
        else:
            try:
                if problem:
                    raise problem
                cut = chunk_document(doc, config)
            except TokenizerUnavailable as exc:
                problem = exc
                uncut.append(url)
                # As it was before, and tried again next time.
                if same_text:
                    cut = relabel(same_text, doc)
                elif old and old.doc_id in ready and may_keep(url, old):
                    doc, cut = old, ready[old.doc_id]
                else:
                    continue
        kept[url] = doc
        chunks.extend(cut)

    if problem and not kept:
        raise problem
    if problem:
        log.warning("%d documents wait for the next update: %s", len(uncut), problem)
    return kept, chunks, uncut


def _to_cut(doc: CleanDocument) -> tuple:
    """All of a document that decides where it is cut."""
    return doc.text, json.dumps(doc.meta.get("page_offsets") or [])


def _purge(folder: Path, current: Path, withheld: set[str]) -> None:
    """Delete the generations not in use that hold text now known to be private."""
    if not withheld:
        return
    for old in folder.glob("gen-*"):
        if old == current:
            continue
        try:
            private_text = withheld & {
                row["canonical_url"] for row in read_jsonl(old / "documents.jsonl")
            }
        except (OSError, ValueError, KeyError):
            private_text = True  # half deleted already, so nobody can say
        if private_text:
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


def _keep_vectors(chunks: list[Chunk], embedder_id: str, titles: bool, cache: _Cache) -> None:
    """Mark the vectors in use, so that they are not cleared out as unused."""
    for chunk in chunks:
        cache.vector(_hash("vector", embedder_id, _to_embed(chunk, titles)))
