"""Which version of a page or file is this, and when did it change?

Every crawl is kept as its own dated run directory, so the bytes of each version
are still on disk. This module numbers those versions and finds them again.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from engine.crawler import skips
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
    # The pages.jsonl row of the most recent capture.
    record: dict = field(default_factory=dict, repr=False)

    @property
    def url(self) -> str:
        """The address it was fetched from, which a page may call something else."""
        return str(self.record.get("url") or "")

    @property
    def is_file(self) -> bool:
        return self.content_path.startswith("docs/")


def _runs(site_dir: Path) -> list[Path]:
    """Finished runs, oldest first."""

    if not site_dir.is_dir():
        return []

    runs = []
    for run_dir in site_dir.iterdir():
        if not (run_dir / "pages.jsonl").is_file():
            continue
        try:
            manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
            runs.append((str(manifest.get("started_at") or ""), run_dir.name, run_dir))
        except (OSError, ValueError, AttributeError):
            # Cut off while it was being saved. What it did list would make the rest
            # of its new pages look like ones already captured.
            log.warning("Ignoring %s: it did not finish", run_dir)

    return [run_dir for _started, _name, run_dir in sorted(runs)]


def all_captures(site_dir: Path) -> Iterator[tuple[Path, str, dict]]:
    """Every record of every run: run folder, canonical address, record. Oldest run first."""

    for run_dir in _runs(site_dir):
        for url, record in _captures(run_dir):
            yield run_dir, url, record


def _captures(run_dir: Path) -> Iterator[tuple[str, dict]]:
    """Each record of a run with its canonical address."""

    try:
        # Not splitlines(): that also splits at characters found inside titles.
        lines = (run_dir / "pages.jsonl").read_text(encoding="utf-8").split("\n")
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
        version.content_path, version.record = path, record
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
        record=record,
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


# A page is taken for removed only when two checks this far apart both say so.
# Sites answer "not found" for pages that exist while they are being worked on.
REMOVAL_GAP = timedelta(hours=1)


def _says_gone(skip: dict) -> bool:
    """True if the site itself said there is nothing at this address any more.

    A timeout, a server error or a refusal says nothing about the page.
    """

    if skip.get("reason") == skips.HTTP_4XX:
        return skip.get("status") in (404, 410)
    return skip.get("reason") in (skips.SOFT_404, skips.MOVED)


# Left out without asking the site for it.
_NEVER_ASKED = {
    skips.MAX_PAGES, skips.MAX_DOCUMENTS, skips.MAX_DEPTH, skips.OFF_SCOPE, skips.CRAWL_STOPPED,
    skips.TOO_OLD,
}


def removals(site_dir: Path, exclude_run_id: str = "") -> tuple[set[str], set[str]]:
    """Addresses captured before that the site no longer has: (suspected, removed).

    Suspected after the first "not found", removed after a second one in a later
    run. Capturing the page again clears it. A page that now calls itself
    something else counts as gone from its old address.

    A page may be fetched from one address and call itself by another. It is only
    gone when both are: a site may drop the one and keep the other. An address
    that has never once served a page says nothing, though, and is not waited for.
    """

    # Canonical address -> the address it was last fetched from.
    source: dict[str, str] = {}
    missing: dict[str, list[datetime]] = {}
    served: set[str] = set()

    for run_dir in _runs(site_dir):
        if run_dir.name == exclude_run_id:
            continue

        # Address fetched -> what the page there called itself, in this run.
        captured: dict[str, set[str]] = {}
        for url, record in _captures(run_dir):
            captured.setdefault(_fetched_from(url, record), set()).add(url)

        if not captured:
            # Nothing at all could be captured: the site was down, whatever it said.
            continue

        names = set().union(*captured.values())
        served |= set(captured)
        gone_from = set(captured)
        unanswered = set()
        for skip in _skipped(run_dir):
            try:
                address = canonicalize(str(skip.get("url") or ""))
            except ValueError:
                continue
            if _says_gone(skip) or skip.get("reason") == skips.DUPLICATE:
                gone_from.add(address)
            elif skip.get("reason") not in _NEVER_ASKED:
                unanswered.add(address)

        checked_at = _started(run_dir)
        for url, address in source.items():
            own_gone = url in gone_from or (url in unanswered and url not in served)
            if address in gone_from and own_gone and url not in names and checked_at:
                missing.setdefault(url, []).append(checked_at)

        for address, urls in captured.items():
            for url in urls:
                source[url] = address
                missing.pop(url, None)

    removed = {
        url
        for url, at in missing.items()
        if len(at) > 1 and max(at) - min(at) >= REMOVAL_GAP
    }
    return set(missing) - removed, removed


def last_checked(site_dir: Path, exclude_run_id: str = "") -> dict[str, str]:
    """When each address was last asked for, whatever the answer."""

    checked: dict[str, str] = {}

    for run_dir in _runs(site_dir):
        started = _started(run_dir)
        if run_dir.name == exclude_run_id or started is None:
            continue
        for url, record in _captures(run_dir):
            checked[_fetched_from(url, record)] = started.isoformat()
        for skip in _skipped(run_dir):
            if skip.get("reason") not in _NEVER_ASKED:
                try:
                    checked[canonicalize(str(skip.get("url") or ""))] = started.isoformat()
                except ValueError:
                    continue

    return checked


def _fetched_from(url: str, record: dict) -> str:
    try:
        return canonicalize(str(record.get("url") or url))
    except ValueError:
        return url


def _started(run_dir: Path) -> datetime | None:
    try:
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        return datetime.fromisoformat(manifest["started_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _skipped(run_dir: Path) -> Iterator[dict]:
    """Everything a run left out, pages and files."""

    for name in ("skipped_pages.jsonl", "failed_documents.jsonl"):
        path = run_dir / name
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").split("\n"):
            try:
                skip = json.loads(line)
            except ValueError:
                continue
            if isinstance(skip, dict):
                yield skip


# Left out for a reason that may be gone next time.
_WORTH_RETRYING = {skips.FETCH_FAILED, skips.HTTP_5XX, skips.CRAWL_STOPPED, skips.WRITE_FAILED}
# In a quick check, also what its small budget had no room for. In a full crawl
# that is most of a large site, which a quick check must not take on.
_WORTH_RETRYING_QUICK = _WORTH_RETRYING | {skips.MAX_PAGES, skips.MAX_DOCUMENTS}


def known_addresses(site_dir: Path, exclude_run_id: str = "") -> set[str]:
    """Every address earlier runs captured or saw a link to.

    A link that is not in here appeared since the last crawl. Addresses that
    failed for a passing reason are left out, so they are tried again.
    """

    known: set[str] = set()

    for run_dir in _runs(site_dir):
        if run_dir.name == exclude_run_id:
            continue

        kind = _kind(run_dir)
        for url, record in _captures(run_dir):
            known.add(url)
            # Nothing on an old item's page was followed, and its sidebar may
            # link to the newest notice.
            if kind != "past":
                known |= linked_from(url, record)

        retry = _WORTH_RETRYING_QUICK if kind == "quick" else _WORTH_RETRYING

        for skip in _skipped(run_dir):
            try:
                if skip["reason"] in retry:
                    known.discard(canonicalize(skip["url"]))
            except (ValueError, KeyError, TypeError):
                continue

    return known


def known_dates(site_dir: Path, exclude_run_id: str = "") -> dict[str, str]:
    """When the items of earlier runs were posted, captured or left out for their age."""

    dates: dict[str, str] = {}

    for run_dir in _runs(site_dir):
        if run_dir.name == exclude_run_id:
            continue
        for url, record in _captures(run_dir):
            if day := (record.get("meta") or {}).get("published"):
                dates[url] = str(day)
        for skip in _skipped(run_dir):
            if skip.get("published"):
                try:
                    dates[canonicalize(str(skip.get("url") or ""))] = str(skip["published"])
                except ValueError:
                    continue

    return dates


# An item that could not be fetched for a question is not asked for again before this.
ASK_AGAIN = timedelta(days=1)


def left_out(site_dir: Path) -> dict[str, dict]:
    """Items that crawls left out for their age, by canonical address: the skip record.

    Added to it: `labels`, all that pages have ever called it; `tried`, whether
    asking for it again is no use; `not_before`, when it may be asked for next if it
    failed. Items that the site no longer has are not returned.
    """

    old: dict[str, dict] = {}
    tried: set[str] = set()
    failed: dict[str, datetime] = {}
    missing: dict[str, datetime] = {}
    gone: set[str] = set()

    for run_dir in _runs(site_dir):
        started, by_itself = _started(run_dir), _kind(run_dir) == "past"
        for skip in _skipped(run_dir):
            try:
                url = canonicalize(str(skip.get("url") or ""))
            except ValueError:
                continue
            reason = skip.get("reason")
            if reason == skips.TOO_OLD:
                before = old.get(url, {})
                labels = [*before.get("labels", []), *(skip.get("labels") or [])]
                # A later mention may say less: a menu, or the sitemap.
                old[url] = {
                    **skip,
                    "title": skip.get("title") or before.get("title") or "",
                    "published": skip.get("published") or before.get("published") or "",
                    "labels": list(dict.fromkeys(labels)),
                }
                continue
            if reason in _NEVER_ASKED:
                continue
            if by_itself and started:
                failed[url] = started
            if reason == skips.MOVED:
                gone.add(url)  # what is there now was captured under its own address
            elif _says_gone(skip):
                # As in removals(): once may be a passing fault.
                if started and started - missing.setdefault(url, started) >= REMOVAL_GAP:
                    gone.add(url)
            elif reason not in _WORTH_RETRYING:
                tried.add(url)
        for url, record in _captures(run_dir):
            for address in (url, _fetched_from(url, record)):
                tried.add(address)
                gone.discard(address)
                missing.pop(address, None)

    return {
        url: {
            **skip,
            "tried": url in tried,
            "not_before": (failed[url] + ASK_AGAIN).isoformat() if url in failed else "",
        }
        for url, skip in old.items()
        if url not in gone
    }


def linked_from(url: str, record: dict, files_only: bool = False) -> set[str]:
    """The canonical address of everything a captured page links to."""

    base = str(record.get("url") or url)
    links = [] if files_only else record.get("links") or []
    found = set()
    for link in [*links, *(record.get("document_links") or [])]:
        try:
            found.add(canonicalize(urljoin(base, link)))
        except ValueError:
            continue
    return found


def _kind(run_dir: Path) -> str:
    """full, quick, or past: a few old items fetched by themselves."""

    try:
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        return str(manifest.get("kind") or "")
    except (OSError, ValueError):
        return ""


def save(path: Path, content: bytes, unchanged_copy: Path | None) -> bytes:
    """Save a capture, sharing the disk space of an earlier copy that says the same.

    Returns the bytes now at `path`. A hard link is a full file of its own as far
    as any reader is concerned, and outlives the run it was linked from.
    """

    path.parent.mkdir(parents=True, exist_ok=True)

    if unchanged_copy is not None:
        try:
            os.link(unchanged_copy, path)
            return path.read_bytes()
        except OSError:
            pass  # Another disk, or a file system without links.

    path.write_bytes(content)
    return content


def copy_of(site_dir: Path, version: Version | None, print_: str) -> Path | None:
    """The saved copy of this very content, if there is one."""

    if version is None or version.fingerprint != print_:
        return None
    return site_dir / version.last_run_id / version.content_path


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
