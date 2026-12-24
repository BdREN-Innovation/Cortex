"""Which version of a page or file is this, and when did it change?

Every crawl is kept as its own dated run directory, so the bytes of each version
are still on disk. This module numbers those versions and finds them again.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from engine.crawler.frontier import canonicalize
from engine.crawler.page_checks import visible_text

log = logging.getLogger(__name__)


def fingerprint(html: str) -> str:
    """Hash what a reader would notice: the text, where links lead, the pictures.

    Not the markup. Many sites send different HTML on every request (tokens,
    generated class names, script data) for a page that has not changed. Clocks and
    countdowns, marked by the browser step, are left out for the same reason.
    """

    soup = BeautifulSoup(html, "html.parser")
    for clock in soup.select("[data-cortex-volatile]"):
        clock.decompose()
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    links = {a["href"].split("#")[0].strip() for a in soup.find_all("a", href=True)}
    # Without the query, which is often a cache buster. Embedded data: images
    # are left out for their size.
    images = {
        urlsplit(image["src"]).path
        for image in soup.find_all("img", src=True)
        if not image["src"].startswith("data:")
    }
    parts = [title, visible_text(str(soup)), *sorted(links), "", *sorted(images)]
    return hashlib.sha256("\n".join(parts).encode("utf-8", errors="replace")).hexdigest()


@dataclass
class Version:
    """One version of one address, as last captured."""

    number: int
    fingerprint: str
    # When this version was first captured, and by which run.
    first_seen: str
    first_run_id: str
    # The most recent capture of it.
    last_seen: str
    last_run_id: str
    content_path: str


def _runs(site_dir: Path) -> list[Path]:
    """Finished runs, oldest first."""

    def started(run_dir: Path) -> tuple[str, str]:
        try:
            manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
            return str(manifest.get("started_at") or ""), run_dir.name
        except (OSError, ValueError):
            return "", run_dir.name

    if not site_dir.is_dir():
        return []

    return sorted((p for p in site_dir.iterdir() if (p / "pages.jsonl").is_file()), key=started)


def _captures(run_dir: Path) -> Iterator[tuple[str, dict]]:
    """Each record of a run with its canonical address."""

    try:
        lines = (run_dir / "pages.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("Could not read %s: %s", run_dir, exc)
        return

    for line in lines:
        try:
            record = json.loads(line)
            yield canonicalize(str(record["canonical_url"])), record
        except (ValueError, KeyError, TypeError):
            continue


def _recorded_fingerprint(run_dir: Path, record: dict) -> str:
    """A record's fingerprint, worked out from the saved bytes for older runs."""

    meta = record.get("meta") or {}

    if meta.get("fingerprint"):
        return str(meta["fingerprint"])

    path = run_dir / str(record.get("content_path") or "")

    if not path.is_file():
        return ""

    if "html" in str(record.get("content_type") or "text/html"):
        return fingerprint(path.read_text(encoding="utf-8", errors="replace"))

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _follow(version: Version | None, run_dir: Path, record: dict) -> Version | None:
    """The version a record holds, given the one before it."""

    print_ = _recorded_fingerprint(run_dir, record)

    if not print_:
        return version

    fetched_at = str(record.get("fetched_at") or "")
    path = str(record.get("content_path") or "")

    if version is not None and version.fingerprint == print_:
        version.last_seen, version.last_run_id = fetched_at, run_dir.name
        version.content_path = path
        return version

    # Prefer what the run wrote down: it stays right after old runs are deleted.
    meta = record.get("meta") or {}
    return Version(
        number=int(meta.get("version") or (version.number + 1 if version else 1)),
        fingerprint=print_,
        first_seen=str(meta.get("version_date") or fetched_at),
        first_run_id=str(meta.get("version_run_id") or run_dir.name),
        last_seen=fetched_at,
        last_run_id=run_dir.name,
        content_path=path,
    )


def latest(site_dir: Path, exclude_run_id: str = "") -> dict[str, Version]:
    """The current version of every address ever captured for a site.

    Looks at all runs, not just the last one: a page the last run had no budget
    for, or could not reach, is not new when it comes back.
    """

    current: dict[str, Version] = {}

    for run_dir in _runs(site_dir):
        if run_dir.name == exclude_run_id:
            continue
        for url, record in _captures(run_dir):
            version = _follow(current.get(url), run_dir, record)
            if version is not None:
                current[url] = version

    return current


def history(site_dir: Path, url: str) -> list[Version]:
    """Every version of one address that is still on disk, oldest first."""

    wanted = canonicalize(url)
    versions: list[Version] = []

    for run_dir in _runs(site_dir):
        for found, record in _captures(run_dir):
            if found != wanted:
                continue
            version = _follow(versions[-1] if versions else None, run_dir, record)
            if version is not None and (not versions or version is not versions[-1]):
                versions.append(version)

    return versions


def stamp(meta: dict, print_: str, previous: Version | None, run_id: str, fetched_at: str) -> str:
    """Write a capture's version into its record. Returns new, changed or unchanged."""

    if previous is None:
        status, number = "new", 1
    elif previous.fingerprint == print_:
        status, number = "unchanged", previous.number
    else:
        status, number = "changed", previous.number + 1

    same = status == "unchanged"
    meta.update(
        {
            "run_id": run_id,
            "change_status": status,
            "fingerprint": print_,
            "version": number,
            # When, and in which run, this version was first captured. The
            # record's own fetched_at says when it was last confirmed.
            "version_date": previous.first_seen if same else fetched_at,
            "version_run_id": previous.first_run_id if same else run_id,
            # The last run holding the version before this one.
            "previous_run_id": previous.last_run_id if status == "changed" else "",
        }
    )
    return status
