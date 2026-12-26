"""Capture a site: fetch pages and linked files, save the bytes, record what was found.

This stage deliberately produces no extracted text. It writes pages.jsonl —
one CrawledPage per captured page and per downloaded file — beside the bytes
those records point at, plus skipped_pages.jsonl and failed_documents.jsonl
saying why everything else was left out.

Raw HTML is preserved exactly as fetched. A normalized representation is used
only for page-change detection so volatile HTML such as scripts, comments,
nonces, and formatting differences do not create unnecessary change events.
Every record carries its version, see versions.py.

Turning captured bytes into documents is engine extract, which Team B owns.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import yaml

from engine.contracts.documents import CrawlManifest, CrawledPage, make_doc_id
from engine.contracts.jsonio import flush
from engine.crawler import sitemap, skips, versions
from engine.crawler.discover import discover, is_document_url
from engine.crawler.fetcher import BrowserUnavailable, FetchPolicy, Fetcher
from engine.crawler.frontier import Frontier, ScopeRules, canonicalize
from engine.crawler.page_checks import page_problem
from engine.crawler.recency import AgeLimit, RecentPolicy, page_number, parse_day
from engine.crawler.render import RenderPolicy
from engine.crawler.skips import Skip

log = logging.getLogger(__name__)


@dataclass
class AssetPolicy:
    """What to download besides HTML."""

    download_documents: bool = True
    max_documents: int = 25


@dataclass
class SitemapPolicy:
    """Whether to use the site's own list of its pages."""

    enabled: bool = True
    max_files: int = 20
    max_urls: int = 5000


# Second-level labels under which organisations register, as in cuet.ac.bd.
_REGISTRY_LABELS = {"ac", "co", "com", "edu", "gov", "net", "org", "sch"}


def _host_of(url: str) -> str:
    """A URL's hostname without "www.", which covers both spellings in scope rules."""

    return (urlsplit(url).hostname or "").removeprefix("www.")


def site_name(url: str) -> str:
    """Name a site after its domain: https://www.cuet.ac.bd/ -> cuet."""

    host = _host_of(url)
    labels = host.split(".")

    if len(labels) < 2 or labels[-1].isdigit():
        return re.sub(r"[^a-z0-9]+", "-", host).strip("-")
    if len(labels) >= 3 and labels[-2] in _REGISTRY_LABELS:
        return labels[-3]
    return labels[-2]


@dataclass
class CrawlConfig:
    """Configuration for one site crawl."""

    site: str
    seeds: list[str]
    allowed_domains: list[str] = field(default_factory=list)
    include_patterns: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    max_depth: int = 3
    max_pages: int = 200
    fetch: FetchPolicy = field(default_factory=FetchPolicy)
    assets: AssetPolicy = field(default_factory=AssetPolicy)
    sitemap: SitemapPolicy = field(default_factory=SitemapPolicy)
    recent: RecentPolicy = field(default_factory=RecentPolicy)

    def __post_init__(self) -> None:
        # Without this an empty list would let the crawl follow links anywhere.
        if not self.allowed_domains:
            self.allowed_domains = list(
                dict.fromkeys(host for seed in self.seeds if (host := _host_of(seed)))
            )

    @classmethod
    def from_url(cls, url: str) -> "CrawlConfig":
        """Default settings for a site nobody has written a config for."""

        if "://" not in url:
            url = f"https://{url}"

        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError(f"Not a web address: {url}")

        return cls.from_dict(
            {
                "site": site_name(url),
                "seeds": [url],
                "max_depth": 5,
                "exclude_patterns": [
                    r"/(?:login|logout|signin|signup|register|cart)(?:[/?]|$)",
                    r"/wp-(?:admin|login|json)",
                    # Services that sit on a subdomain and hold no information.
                    r"^https?://(?:pay|payment|login|sso|auth|mail|webmail|erp|lms|moodle)\.",
                    # Calendars link to the next month for ever.
                    r"[?&](?:ical|tribe-bar-date|eventDate|replytocom)=",
                ],
                "assets": {"max_documents": 100},
                # Some sites put every notice they ever published on one page.
                "fetch": {"delay_seconds": 1.5, "max_bytes": 15_000_000},
            }
        )

    @classmethod
    def from_dict(cls, payload: dict) -> "CrawlConfig":
        """Build a CrawlConfig from parsed YAML."""

        fetch_data = payload.get("fetch") or {}
        asset_data = payload.get("assets") or {}

        fetch_fields = {
            "user_agent",
            "delay_seconds",
            "timeout_seconds",
            "max_retries",
            "max_bytes",
            "max_asset_bytes",
            "obey_robots",
            "concurrency",
        }

        asset_fields = {
            "download_documents",
            "max_documents",
        }

        fetch_config = {
            key: value
            for key, value in fetch_data.items()
            if key in fetch_fields
        }

        asset_config = {
            key: value
            for key, value in asset_data.items()
            if key in asset_fields
        }

        # Unlike the sections above, an unknown key here is an error: a misspelt
        # selector would otherwise look like a site that does not work.
        render = RenderPolicy(**(payload.get("render") or {}))
        sitemap_policy = SitemapPolicy(**(payload.get("sitemap") or {}))

        return cls(
            site=str(payload["site"]),
            seeds=list(payload.get("seeds", [])),
            allowed_domains=list(payload.get("allowed_domains", [])),
            include_patterns=list(payload.get("include_patterns", [])),
            exclude_patterns=list(payload.get("exclude_patterns", [])),
            max_depth=int(payload.get("max_depth", 3)),
            max_pages=int(payload.get("max_pages", 200)),
            fetch=FetchPolicy(**fetch_config, render=render),
            assets=AssetPolicy(**asset_config),
            sitemap=sitemap_policy,
            recent=RecentPolicy(**(payload.get("recent") or {})),
        )


def _utcnow() -> datetime:
    """Return the current UTC time."""

    return datetime.now(timezone.utc)


def _safe_filename(value: str, fallback: str = "asset") -> str:
    """Turn a URL/path-derived value into a safe filesystem filename."""

    value = value.strip()

    if not value:
        value = fallback

    value = value.replace("\\", "_").replace("/", "_")
    value = value.replace("..", "_")

    value = re.sub(
        r'[<>:"|?*\x00-\x1f]',
        "_",
        value,
    )

    stem = value.split(".")[0].upper()

    reserved = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }

    if stem in reserved:
        value = f"_{value}"

    value = value.strip(" .")

    if not value:
        value = fallback

    if len(value) > 180:
        value = value[:180]

    return value


def _write_jsonl(path: Path, records: list[dict]) -> None:
    """Write dictionaries as one JSON object per line, all of them or no file."""

    partial = path.with_name(path.name + ".part")
    with partial.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(
                json.dumps(
                    record,
                    ensure_ascii=False,
                    default=str,
                )
                + "\n"
            )
    flush(partial)
    os.replace(partial, path)


def _config_to_dict(config: CrawlConfig) -> dict:
    """Convert crawl configuration into a manifest-friendly dictionary."""

    return {
        "site": config.site,
        "seeds": config.seeds,
        "allowed_domains": config.allowed_domains,
        "include_patterns": config.include_patterns,
        "exclude_patterns": config.exclude_patterns,
        "max_depth": config.max_depth,
        "max_pages": config.max_pages,
        "fetch": {
            "user_agent": config.fetch.user_agent,
            "delay_seconds": config.fetch.delay_seconds,
            "timeout_seconds": config.fetch.timeout_seconds,
            "max_retries": config.fetch.max_retries,
            "max_bytes": config.fetch.max_bytes,
            "max_asset_bytes": config.fetch.max_asset_bytes,
            "obey_robots": config.fetch.obey_robots,
            "concurrency": config.fetch.concurrency,
        },
        "assets": {
            "download_documents": config.assets.download_documents,
            "max_documents": config.assets.max_documents,
        },
        "render": asdict(config.fetch.render),
        "sitemap": asdict(config.sitemap),
        "recent": asdict(config.recent),
    }


def _make_run_id(site: str) -> str:
    """Create a sortable UTC run ID."""

    timestamp = _utcnow().strftime("%Y%m%dT%H%M%SZ")
    return f"{site}-{timestamp}"






def _document_subfolder(url: str) -> str:
    """Derive a section-name subfolder from a document URL's path."""

    path = urlsplit(url).path.strip("/")
    segments = path.split("/")

    if not segments or not segments[0]:
        return "misc"

    return _safe_filename(segments[0], fallback="misc")








# The extension for a file whose address has none, such as /file.php?id=7.
_FILE_SUFFIXES = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "text/csv": ".csv",
}


def _file_suffix(content_type: str) -> str:
    """The extension for a Content-Type header, or "" if it is no kind of file we keep."""

    return _FILE_SUFFIXES.get(content_type.split(";")[0].strip().lower(), "")


def _document_filename(url: str, ordinal: int, content_type: str = "") -> str:
    """Create a safe filename for a downloaded document."""

    path = urlsplit(url).path
    name = Path(path).name

    if not name:
        name = f"document-{ordinal}.bin"

    name = _safe_filename(
        name,
        fallback=f"document-{ordinal}.bin",
    )

    if not is_document_url(url):
        name += _file_suffix(content_type)

    return f"{ordinal:04d}-{name}"


# Content types too vague for Team B to route on; the extension says more.
_GENERIC_CONTENT_TYPES = {"", "application/octet-stream", "binary/octet-stream"}


def _document_content_type(header: str, url: str) -> str:
    """The media type of a downloaded file, such as application/pdf."""

    media_type = header.split(";")[0].strip().lower()

    if media_type in _GENERIC_CONTENT_TYPES:
        media_type = (
            mimetypes.guess_type(urlsplit(url).path)[0]
            or media_type
            or "application/octet-stream"
        )

    return media_type


# One part in this many of a crawl's budget goes to addresses from earlier crawls.
RECHECK_SHARE = 5
# How many addresses already judged removed a crawl tries again, in case they are back.
RECHECK_REMOVED = 50
# The most files taken for each item that is asked for by itself.
FILES_PER_ITEM = 5


def _to_recheck(
    previous: dict[str, versions.Version],
    suspected: set[str],
    removed: set[str],
    checked: dict[str, str],
    quick: bool,
) -> tuple[list[tuple[str, versions.Version]], list[tuple[str, versions.Version]]]:
    """Pages and files of earlier crawls to look at again: those a check has cast
    doubt on, then the longest unchecked."""

    due: tuple[list, list] = ([], [])
    back: tuple[list, list] = ([], [])

    for url, version in previous.items():
        if not version.url or (quick and url not in suspected):
            continue
        (back if url in removed else due)[version.is_file].append((url, version))

    def turn(item: tuple[str, versions.Version]) -> tuple[bool, str]:
        url, version = item
        return url not in suspected, checked.get(canonicalize(version.url), "")

    return tuple(
        sorted(due[kind], key=turn) + sorted(back[kind], key=turn)[:RECHECK_REMOVED]
        for kind in (False, True)
    )


async def _download_document(
    fetcher: Fetcher,
    document_url: str,
    canonical_url: str,
    parent: CrawledPage,
    ordinal: int,
    docs_dir: Path,
    previous: versions.Version | None = None,
) -> CrawledPage | Skip:
    """Download one linked file into docs/ and describe it as a CrawledPage.

    `content_path` is the file in docs/, and `parent_url` is the page that
    linked it: a file has no page of its own, so that is how a reader holding
    it finds their way back. Returns a Skip when the file was not saved.
    """

    asset = await fetcher.fetch_asset(document_url)

    if isinstance(asset, Skip):
        return asset

    if "html" in asset.content_type.lower() and asset.content.lstrip()[:1] == b"<":
        problem, _detail = page_problem(asset.content.decode("utf-8", errors="replace"), 0)
        return Skip(
            url=document_url,
            reason=skips.BLOCKED if problem == skips.BLOCKED else skips.SOFT_404,
            status=asset.status,
            detail="a web page came back instead of the file",
        )

    subfolder = _document_subfolder(document_url)
    filename = _document_filename(document_url, ordinal, asset.content_type)
    document_path = docs_dir / subfolder / filename

    digest = hashlib.sha256(asset.content).hexdigest()

    try:
        versions.save(
            document_path,
            asset.content,
            versions.copy_of(docs_dir.parent.parent, previous, digest),
        )

    except OSError as exc:
        log.exception("Failed to save document %s", document_url)

        return Skip(
            url=document_url,
            reason=skips.WRITE_FAILED,
            status=asset.status,
            detail=repr(exc),
        )

    return CrawledPage(
        page_id=make_doc_id(canonical_url),
        url=document_url,
        canonical_url=canonical_url,
        status=asset.status,
        content_type=_document_content_type(asset.content_type, document_url),
        content_path=f"docs/{subfolder}/{filename}",
        fetched_at=asset.fetched_at.isoformat(),
        # A file is a leaf, one hop below the page that linked it.
        depth=parent.depth + 1,
        parent_url=parent.canonical_url,
        meta={
            "source": "document",
            "bytes": len(asset.content),
            "content_sha256": digest,
            "elapsed_ms": asset.elapsed_ms,
            "fetcher": "httpx",
            "final_url": asset.url,
        },
    )


def _page_address(canonical_tag: str, page_url: str, rules: ScopeRules) -> str:
    """Which address identifies a page: its canonical tag, unless that is a mistake.

    Many sites put one fixed canonical tag in a shared template, naming the home
    page or a development host. Believing it would make every page a duplicate of
    the first. Page 2 of a list often names page 1, and has entries of its own.
    """

    if not canonical_tag or urlsplit(page_url).fragment:
        return page_url

    if rules.out_of_scope_reason(canonical_tag, 0) is not None:
        return page_url

    if (page_number(page_url)[1] or 1) > 1 and page_number(canonical_tag)[1] is None:
        return page_url

    names_home = urlsplit(canonical_tag).path in {"", "/"} and not urlsplit(canonical_tag).query
    is_home = urlsplit(page_url).path in {"", "/", "/index.html", "/index.php", "/home"}

    return page_url if names_home and not is_home else canonical_tag


def _why_old(day: date | None, stated: str) -> str:
    if stated:
        return ""
    if day:
        return f"no date, but not changed since {day}"
    return "a further page of a list that is already too old"


def _stamp_day(meta: dict, ages: AgeLimit, dated: bool, addresses: list[str]) -> None:
    """Record when an item was posted: the latest day known for any of its addresses.

    `dated` tells an item whose day is not known yet, which a later crawl may
    find out, from a page or file that has none, such as a fee table.
    """

    days = []
    for url in addresses if dated else []:
        try:
            days.append(ages.published(canonicalize(url), url))
        except ValueError:
            continue
    day = max(filter(None, days), default=None)
    meta.update(dated=dated, published=day.isoformat() if day else "")


async def crawl_async(
    config: CrawlConfig,
    out_root: str | Path = "data",
    run_id: str | None = None,
    quick: bool = False,
    only: dict[str, str] | None = None,
) -> Path:
    """Capture one site asynchronously and write its crawl artifacts.

    With `quick`, only the seeds are visited, plus links on them that no earlier
    crawl has seen.

    With `only`, nothing but those pages and files is captured, however old, and
    the files that such a page links to. It maps each address to the page that
    links to it.
    """

    if only is not None:
        config = replace(
            config,
            seeds=[url for url in only if not is_document_url(url)],
            max_depth=0,
            max_pages=len(only),
            sitemap=SitemapPolicy(enabled=False),
            recent=RecentPolicy(days=0, sections=config.recent.sections),
            assets=replace(config.assets, max_documents=len(only) * FILES_PER_ITEM),
        )

    if not config.seeds and not only:
        raise ValueError(
            "Crawl configuration has no seeds"
        )

    if config.fetch.delay_seconds < 1.0:
        raise ValueError(
            "delay_seconds must be at least 1.0"
        )

    if config.fetch.concurrency < 1:
        raise ValueError(
            "concurrency must be at least 1"
        )

    run_id = (
        run_id
        or _make_run_id(
            config.site
        )
    )

    run_dir = (
        Path(out_root)
        / "sites"
        / config.site
        / run_id
    )

    raw_dir = run_dir / "raw"
    docs_dir = run_dir / "docs"

    raw_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    docs_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    previous_versions = versions.latest(run_dir.parent, exclude_run_id=run_id)
    known = versions.known_addresses(run_dir.parent, exclude_run_id=run_id) if quick else set()

    # Captured earlier, and to be looked at again even if nothing links to them
    # now. Without this, a page the site has removed would never be noticed.
    suspected, removed = versions.removals(run_dir.parent, exclude_run_id=run_id)
    # A link to a page that was gone is news again: the page may be back.
    known -= removed | {
        canonicalize(previous_versions[url].url)
        for url in removed & previous_versions.keys()
        if previous_versions[url].url
    }
    checked = versions.last_checked(run_dir.parent, exclude_run_id=run_id)
    recheck_pages, recheck_files = _to_recheck(
        previous_versions, suspected, removed, checked, quick
    )
    if only is not None:
        recheck_pages, recheck_files = [], []
    ages = AgeLimit(config.recent, _utcnow().date())
    for url, day in versions.known_dates(run_dir.parent, exclude_run_id=run_id).items():
        ages.saw(url, parse_day(day))
    for url, version in previous_versions.items():
        # Only files: an old page may be a list, which has new items all the time.
        if version.is_file:
            ages.existed(url, parse_day(version.first_seen))
    if only is not None:
        # Their menus link to files of the site at large, which are not wanted. What
        # only a list of notices has linked may well be an item's attachment.
        known = set(previous_versions)
        for _run, page_url, record in versions.all_captures(run_dir.parent):
            if not ages.sections.covers(page_url):
                known |= versions.linked_from(page_url, record, files_only=True)
        known -= {canonicalize(url) for url in only}

    # What a check has cast doubt on is asked for again, however old it is.
    doubted = suspected | removed

    def is_old(url: str, version: versions.Version) -> bool:
        return url not in doubted and bool(
            ages.too_old(
                url,
                version.url,
                listed_on=str(version.record.get("parent_url") or ""),
                is_file=version.is_file,
            )
        )

    # Past the age limit an item is only looked at to see if it is still there. No
    # more of them in one crawl than this, or it would download them all again.
    old_pages_left = config.max_pages // RECHECK_SHARE
    old_files_left = config.assets.max_documents // RECHECK_SHARE
    # Part of each budget is theirs. On a site with more links than budget they
    # would otherwise never get a turn, and removed pages would stay for ever.
    reserved_pages = min(len(recheck_pages), config.max_pages // RECHECK_SHARE)
    reserved_files = min(len(recheck_files), config.assets.max_documents // RECHECK_SHARE)
    # Address -> the pages it has stood for: itself, and any fetched from it.
    captured_from: dict[str, set[str]] = {url: {url} for url in previous_versions}
    for url, version in previous_versions.items():
        if version.url:
            captured_from.setdefault(canonicalize(version.url), set()).add(url)

    started_at = _utcnow()

    rules = ScopeRules(
        allowed_domains=config.allowed_domains,
        include_patterns=config.include_patterns,
        exclude_patterns=config.exclude_patterns,
        max_depth=config.max_depth,
    )

    frontier = Frontier(
        config.seeds,
        rules,
    )

    def is_known(base_url: str, link: str) -> bool:
        """True for a link a quick check has no reason to follow."""
        try:
            return canonicalize(urljoin(base_url, link)) in known
        except ValueError:
            return False

    seeds = {canonicalize(seed) for seed in config.seeds}
    # Links left alone for their age, by canonical URL.
    aged: dict[str, Skip] = {}
    aged_files: dict[str, Skip] = {}
    # What pages call the items they link to, by canonical URL.
    titles: dict[str, list[str]] = {}
    # Doubted items that this crawl asked for in spite of their age.
    asked_again: set[str] = set()

    def is_aged(url: str, parent_url: str, depth: int) -> bool:
        """True, and noted, for an item or a further page of a list that is too old."""
        try:
            key = canonicalize(url)
        except ValueError:
            return False
        if key in asked_again or not rules.in_scope(key, 0):
            return False
        # A page the config names is wanted, unless it is only page 7 of a list.
        day = None if key in seeds else ages.too_old(key, key)
        if day is None and not ages.past_the_end(key):
            # It may have been left out before a page showed its date.
            aged.pop(key, None)
            return False
        if key not in written_canonical_urls:
            aged[key] = Skip(
                url=key,
                reason=skips.TOO_OLD,
                detail=_why_old(day, ages.stated(key, key)),
                parent_url=parent_url,
                depth=depth,
                published=ages.stated(key, key),
            )
        return True

    def follow(base_url: str, links: list[str], depth: int) -> None:
        wanted = []
        for link in links:
            if is_known(base_url, link):
                continue
            try:
                url = urljoin(base_url, link.strip())
            except ValueError:
                url = ""
            if not url or not is_aged(url, base_url, depth + 1):
                wanted.append(link)
        frontier.add_links(base_url, wanted, depth)

    def skip_page(
        url: str,
        depth: int,
        reason: str,
        detail: str = "",
    ) -> None:
        """Record why a URL taken off the frontier is not in pages.jsonl."""

        skipped_pages.append(
            Skip(
                url=url,
                reason=reason,
                detail=detail,
                parent_url=frontier.parent_of(url),
                depth=depth,
            )
        )

    pages: list[CrawledPage] = []
    errors: list[dict] = []

    written_canonical_urls: set[str] = set()

    sitemap_found = 0
    file_changes: Counter[str] = Counter()
    pages_fetched = 0
    pages_written = 0
    pages_skipped = 0
    documents_saved = 0

    pages_new = 0
    pages_changed = 0
    pages_unchanged = 0

    assets_saved: dict[str, str] = {}

    skipped_pages: list[Skip] = []
    failed_documents: list[Skip] = []

    # Every linked file already downloaded or given up on, by canonical URL,
    # so a file linked from many pages is only tried once.
    documents_seen: set[str] = set()

    try:
        async with Fetcher(
            config.fetch
        ) as fetcher:

            # Sitemap pages wait until followed links run out. A sitemap is often
            # thousands of news posts, which would use up the page budget before
            # the pages the site's own menu points to.
            sitemap_urls: list[str] = []
            last_changed: dict[str, str] = {}

            if config.sitemap.enabled:
                # include_patterns describe pages, so only the domain applies to
                # the sitemap files themselves.
                own_domains = ScopeRules(allowed_domains=config.allowed_domains)

                try:
                    sitemap_urls = await sitemap.collect(
                        fetcher,
                        config.seeds,
                        lambda url: own_domains.in_scope(url, 0),
                        max_files=config.sitemap.max_files,
                        max_urls=config.sitemap.max_urls,
                        changed=last_changed,
                    )
                    for url, day in last_changed.items():
                        try:
                            ages.existed(canonicalize(url), parse_day(day))
                        except ValueError:
                            continue

                except Exception as exc:
                    errors.append({"stage": "sitemap", "error": repr(exc)})
                    log.exception("Failed to read the sitemap")

            sitemap_found = len(sitemap_urls)

            def use_sitemap() -> None:
                """Queue the sitemap's pages. Linked files keep their own route."""
                while sitemap_urls:
                    url = sitemap_urls.pop(0)
                    if not is_document_url(url) and not is_aged(url, "sitemap", 1):
                        frontier.add(url, 1, parent_url="sitemap")

            # Linked files there was no room for: address, linking page, skip record.
            turned_away: dict[str, tuple[str, CrawledPage, Skip]] = {}

            async def keep_file(
                document_url: str, document_key: str, parent: CrawledPage, posted: str = ""
            ) -> None:
                """Download one file and record what came of it.

                `posted` is the day an earlier crawl gave it, if this one finds none.
                """
                nonlocal documents_saved
                earlier = previous_versions.get(document_key)

                try:
                    outcome = await _download_document(
                        fetcher,
                        document_url,
                        document_key,
                        parent,
                        documents_saved + 1,
                        docs_dir,
                        earlier,
                    )
                except Exception as exc:
                    log.exception("Failed to fetch document %s", document_url)
                    outcome = Skip(
                        url=document_url, reason=skips.FETCH_FAILED, detail=repr(exc)
                    )

                if isinstance(outcome, Skip):
                    outcome.parent_url = parent.canonical_url
                    outcome.depth = parent.depth + 1
                    failed_documents.append(outcome)

                    stage = {
                        skips.FETCH_FAILED: "fetch_document",
                        skips.WRITE_FAILED: "write_document",
                    }.get(outcome.reason)
                    if stage:
                        errors.append(
                            {"url": document_url, "stage": stage, "error": outcome.detail}
                        )
                    return

                documents_saved += 1
                linked_on = [url for url in (parent.url, parent.canonical_url) if url]
                _stamp_day(
                    outcome.meta, ages,
                    any(ages.sections.covers(url) for url in [document_url, *linked_on]),
                    [document_key, document_url],
                )
                if outcome.meta["dated"] and not outcome.meta["published"]:
                    # What is attached to a notice is as old as the notice.
                    on_items = [url for url in linked_on if ages.sections.is_item(url)]
                    _stamp_day(outcome.meta, ages, True, on_items)
                if posted and not outcome.meta["published"]:
                    outcome.meta.update(dated=True, published=posted)
                file_status = versions.stamp(
                    outcome.meta,
                    outcome.meta["content_sha256"],
                    earlier,
                    run_id,
                    outcome.fetched_at,
                )
                file_changes[file_status] += 1
                assets_saved[document_url] = outcome.content_path
                # The row goes in straight after the download, next to the page
                # that linked the file.
                pages.append(outcome)
                log.info("Saved document %s -> %s", document_url, outcome.content_path)

            for url, parent_url in (only or {}).items():
                if is_document_url(url) and rules.in_scope(url, 0):
                    documents_seen.add(canonicalize(url))
                    # Only its address and depth are used, to describe the file.
                    parent = CrawledPage(
                        page_id="", url=parent_url, canonical_url=parent_url, status=0,
                        content_type="", content_path="", fetched_at="",
                    )
                    await keep_file(url, canonicalize(url), parent)

            async def keep_unnamed_file(url: str, depth: int) -> None:
                """Save what looked like a page and turned out to be a file."""
                parent_url = frontier.parent_of(url)
                posted = ages.too_old(url, url, listed_on=parent_url, is_file=True)

                if posted:
                    stated = ages.stated(url, url)
                    aged_files.setdefault(
                        url,
                        Skip(
                            url=url,
                            reason=skips.TOO_OLD,
                            detail=_why_old(posted, stated),
                            parent_url=parent_url,
                            depth=depth,
                            published=stated,
                        ),
                    )
                    return

                documents_seen.add(url)
                # Only its address and depth are used, to describe the file.
                parent = CrawledPage(
                    page_id="", url=parent_url, canonical_url=parent_url, status=0,
                    content_type="", content_path="", fetched_at="", depth=max(depth - 1, 0),
                )

                if documents_saved < config.assets.max_documents - reserved_files:
                    await keep_file(url, url, parent)
                    return

                outcome = Skip(
                    url=url,
                    reason=skips.MAX_DOCUMENTS,
                    detail=f"assets.max_documents is {config.assets.max_documents}",
                    parent_url=parent_url,
                    depth=depth,
                )
                failed_documents.append(outcome)
                turned_away[url] = (url, parent, outcome)

            # Earlier pages whose own address was just asked for. If that did not
            # bring them back, the address they were once found at is asked too.
            second_tries: list[tuple[str, versions.Version]] = []

            while pages_fetched < config.max_pages:
                if not frontier:
                    use_sitemap()

                remaining = (
                    config.max_pages
                    - pages_fetched
                )

                batch_size = min(
                    config.fetch.concurrency,
                    remaining,
                )

                batch: list[
                    tuple[str, int]
                ] = []

                # Decided for the whole batch: while it runs, its links are not
                # known yet, and they come before earlier pages.
                recheck_now = (
                    not frontier or pages_fetched >= config.max_pages - reserved_pages
                )
                # Pages whose own address did not answer: try where they were found.
                recheck_pages[:0] = second_tries
                second_tries = []

                while len(batch) < batch_size:
                    if recheck_pages and recheck_now:
                        url, version = recheck_pages.pop(0)
                        if url in written_canonical_urls:
                            continue
                        linked = {url, canonicalize(version.url)} & aged.keys()
                        if linked and url not in doubted:
                            continue  # still linked, so still there
                        if is_old(url, version):
                            if not old_pages_left:
                                continue
                            old_pages_left -= 1
                        for address in linked:
                            asked_again.add(address)
                            del aged[address]
                        # At its own depth. Any less, and every crawl would
                        # follow links deeper into the site than the last.
                        depth = min(int(version.record.get("depth") or 0), config.max_depth)
                        own = frontier.take(url, depth, "earlier crawl")
                        if own:
                            batch.append(own)
                            if canonicalize(version.url) != url:
                                second_tries.append((url, version))
                            continue
                        earlier = frontier.take(version.url, depth, "earlier crawl")
                        if earlier:
                            batch.append(earlier)
                    elif frontier:
                        url, depth = frontier.pop()
                        # Its date may have turned up while it was waiting.
                        if not is_aged(url, frontier.parent_of(url), depth):
                            batch.append((url, depth))
                    else:
                        break

                if not batch:
                    if frontier or sitemap_urls or recheck_pages:
                        continue
                    break

                batch_urls = [
                    url
                    for url, _depth in batch
                ]

                log.info(
                    "Crawling HTML batch: "
                    "size=%d remaining=%d",
                    len(batch_urls),
                    remaining,
                )

                try:
                    results = await fetcher.fetch_many(
                        batch_urls
                    )

                except BrowserUnavailable:
                    raise  # ends the crawl, which then counts as failed

                except Exception as exc:
                    pages_skipped += len(
                        batch_urls
                    )

                    errors.append(
                        {
                            "urls": batch_urls,
                            "stage": "fetch_batch",
                            "error": repr(exc),
                        }
                    )

                    for batch_url, depth in batch:
                        skip_page(
                            batch_url,
                            depth,
                            skips.FETCH_FAILED,
                            repr(exc),
                        )

                    log.exception(
                        "Failed to fetch HTML batch"
                    )

                    continue

                for (batch_url, depth), result in zip(
                    batch,
                    results,
                ):
                    if (
                        isinstance(result, Skip)
                        and result.reason == skips.NOT_HTML
                        and _file_suffix(result.detail)
                        and config.assets.download_documents
                    ):
                        if batch_url not in documents_seen:
                            await keep_unnamed_file(batch_url, depth)
                        continue

                    if isinstance(result, Skip):
                        pages_skipped += 1

                        result.parent_url = frontier.parent_of(
                            batch_url
                        )
                        result.depth = depth

                        if result.url != batch_url:
                            # Sent on to a "not found" page: it is the address
                            # asked for that is gone.
                            result.detail = f"{result.detail} at {result.url}".strip()
                            result.url = batch_url

                        skipped_pages.append(result)

                        follow(batch_url, result.links, depth)

                        continue

                    raw_page = result
                    earlier_urls = captured_from.get(batch_url, set())

                    if raw_page.url != batch_url:
                        # Redirected. The content belongs to the final address,
                        # which may be one this crawl must not capture.
                        scope_reason = rules.out_of_scope_reason(raw_page.url, depth)

                        if scope_reason is not None:
                            pages_skipped += 1
                            skip_page(
                                batch_url,
                                depth,
                                skips.MOVED if earlier_urls or only is not None else scope_reason,
                                f"redirected to {raw_page.url}",
                            )
                            continue

                        frontier.mark_seen(raw_page.url)

                    pages_fetched += 1

                    try:
                        discovered = discover(
                            raw_page.html,
                            raw_page.url,
                        )

                    except Exception as exc:
                        pages_skipped += 1

                        skip_page(
                            batch_url,
                            depth,
                            skips.DISCOVER_FAILED,
                            repr(exc),
                        )

                        errors.append(
                            {
                                "url": raw_page.url,
                                "stage": "discover",
                                "error": repr(exc),
                            }
                        )

                        log.exception(
                            "Failed to discover "
                            "page metadata for %s",
                            raw_page.url,
                        )

                        continue

                    canonical_source = _page_address(
                        discovered.canonical_url,
                        raw_page.url,
                        rules,
                    )

                    try:
                        canonical_url = canonicalize(
                            canonical_source
                        )

                    except ValueError:
                        log.warning(
                            "Invalid canonical URL %s; "
                            "falling back to fetched URL",
                            canonical_source,
                        )

                        try:
                            canonical_url = canonicalize(
                                raw_page.url
                            )

                        except ValueError:
                            pages_skipped += 1

                            skip_page(
                                batch_url,
                                depth,
                                skips.INVALID_URL,
                                f"Invalid canonical URL: {canonical_source}",
                            )

                            errors.append(
                                {
                                    "url": raw_page.url,
                                    "stage": "canonicalize",
                                    "error": (
                                        "Invalid canonical URL: "
                                        f"{canonical_source}"
                                    ),
                                }
                            )

                            continue

                    moved = raw_page.url != batch_url and (
                        bool(earlier_urls - {canonical_url}) or only is not None
                    )

                    if moved:
                        skip_page(
                            batch_url, depth, skips.MOVED, f"redirected to {raw_page.url}"
                        )

                    if canonical_url in written_canonical_urls:
                        pages_skipped += 1

                        if not moved:
                            skip_page(
                                batch_url,
                                depth,
                                skips.DUPLICATE,
                                f"{canonical_url} was already captured",
                            )

                        log.info(
                            "Skipping duplicate "
                            "canonical page: %s",
                            canonical_url,
                        )

                        try:
                            follow(
                                raw_page.url,
                                discovered.links,
                                depth,
                            )

                        except Exception as exc:
                            errors.append(
                                {
                                    "url": raw_page.url,
                                    "stage": (
                                        "discover_links_duplicate"
                                    ),
                                    "error": repr(exc),
                                }
                            )

                            log.exception(
                                "Failed to add links "
                                "from duplicate page %s",
                                raw_page.url,
                            )

                        continue

                    for link, title in discovered.link_titles.items():
                        try:
                            key = canonicalize(link)
                        except ValueError:
                            continue
                        if title not in titles.setdefault(key, []):
                            titles[key].append(title)

                    for link, day in discovered.link_dates.items():
                        try:
                            ages.saw(canonicalize(link), parse_day(day))
                        except ValueError:
                            continue
                    ages.read_list(
                        raw_page.url,
                        [
                            day
                            for link, shown in discovered.link_dates.items()
                            if (is_document_url(link) or ages.sections.is_item(link))
                            and (day := parse_day(shown))
                        ],
                    )

                    # Its own date is only known now. An item captured before
                    # stays: this visit was to see whether it is still there.
                    is_item = ages.sections.is_item(canonical_url) or (
                        # Its canonical tag may name it as an ordinary page.
                        ages.sections.is_item(raw_page.url)
                        and not ages.sections.covers(canonical_url)
                    )
                    if is_item:
                        # A list may link it by another address than its own.
                        names = {batch_url, canonicalize(raw_page.url), canonical_url}
                        stated = [day for name in names if (day := ages.published(name, name))]
                        for name in names:
                            ages.saw(
                                name, max(stated) if stated else parse_day(discovered.published)
                            )
                        if canonical_url not in previous_versions and is_aged(
                            canonical_url, frontier.parent_of(batch_url), depth
                        ):
                            is_aged(batch_url, frontier.parent_of(batch_url), depth)
                            pages_skipped += 1
                            continue

                    page_print = versions.fingerprint(raw_page.html)
                    previous_version = previous_versions.get(canonical_url)

                    page_id = make_doc_id(
                        canonical_url
                    )

                    html_subfolder = _document_subfolder(
                        raw_page.url
                    )

                    html_subfolder_dir = (
                        raw_dir / html_subfolder
                    )

                    html_subfolder_dir.mkdir(
                        parents=True,
                        exist_ok=True,
                    )

                    html_filename = (
                        f"{page_id}.html"
                    )

                    html_path = (
                        html_subfolder_dir
                        / html_filename
                    )

                    try:
                        # Raw bytes/content remain untouched for downstream. A page
                        # that says the same as before keeps the earlier copy.
                        saved = versions.save(
                            html_path,
                            raw_page.html.encode("utf-8", errors="replace"),
                            versions.copy_of(run_dir.parent, previous_version, page_print),
                        )

                    except OSError as exc:
                        pages_skipped += 1

                        skip_page(
                            batch_url,
                            depth,
                            skips.WRITE_FAILED,
                            repr(exc),
                        )

                        errors.append(
                            {
                                "url": raw_page.url,
                                "stage": "write_html",
                                "error": repr(exc),
                            }
                        )

                        log.exception(
                            "Failed to save HTML "
                            "for %s",
                            raw_page.url,
                        )

                        continue

                    written_canonical_urls.add(
                        canonical_url
                    )

                    relative_content_path = str(
                        Path("raw")
                        / html_subfolder
                        / html_filename
                    ).replace(
                        "\\",
                        "/",
                    )

                    page_record = CrawledPage(
                        page_id=page_id,
                        url=raw_page.url,
                        canonical_url=canonical_url,
                        status=raw_page.status,
                        content_type=(
                            raw_page.headers.get(
                                "Content-Type",
                                (
                                    "text/html; "
                                    "charset=utf-8"
                                ),
                            )
                        ),
                        content_path=(
                            relative_content_path
                        ),
                        fetched_at=(
                            raw_page
                            .fetched_at
                            .isoformat()
                        ),
                        depth=depth,
                        links=discovered.links,
                        document_links=(
                            discovered.document_links
                        ),
                        parent_url="",
                        meta={
                            "lang": discovered.lang,
                            "elapsed_ms": (
                                raw_page.elapsed_ms
                            ),
                            "fetcher": (
                                raw_page.headers.get(
                                    "X-Cortex-Fetcher",
                                    "crawl4ai",
                                )
                            ),
                            # Why the browser was used, and anything on the page
                            # it could not load. Empty for plain HTTP.
                            "browser_reason": raw_page.headers.get(
                                "X-Cortex-Browser-Reason", ""
                            ),
                            "render_notes": raw_page.headers.get(
                                "X-Cortex-Render-Notes", ""
                            ),

                            "content_sha256": hashlib.sha256(saved).hexdigest(),
                            "heading": discovered.heading,
                            "document_labels": discovered.document_labels,
                        },
                    )

                    _stamp_day(
                        page_record.meta, ages, is_item, [canonical_url, raw_page.url, batch_url]
                    )

                    change_status = versions.stamp(
                        page_record.meta,
                        page_print,
                        previous_version,
                        run_id,
                        page_record.fetched_at,
                    )

                    pages.append(
                        page_record
                    )

                    pages_written += 1

                    if change_status == "new":
                        pages_new += 1

                    elif (
                        change_status
                        == "changed"
                    ):
                        pages_changed += 1

                    else:
                        pages_unchanged += 1

                    log.debug(
                        "Change status: "
                        "%s -> %s",
                        canonical_url,
                        change_status,
                    )

                    try:
                        follow(
                            raw_page.url,
                            discovered.links,
                            depth,
                        )

                    except Exception as exc:
                        errors.append(
                            {
                                "url": raw_page.url,
                                "stage": "discover_links",
                                "error": repr(exc),
                            }
                        )

                        log.exception(
                            "Failed to add discovered "
                            "links from %s",
                            raw_page.url,
                        )

                    if config.assets.download_documents:
                        for document_url in (
                            discovered.document_links
                        ):
                            try:
                                document_key = canonicalize(
                                    document_url
                                )

                            except ValueError:
                                document_key = document_url

                            if document_key in documents_seen or document_key in known:
                                continue

                            scope_reason = rules.out_of_scope_reason(
                                document_url,
                                0,
                            )
                            posted = ages.too_old(
                                document_key, document_url, listed_on=raw_page.url, is_file=True
                            )
                            if posted and scope_reason is None:
                                # Not the last word: a page that is no list of
                                # notices may link the same file.
                                aged_files.setdefault(
                                    document_key,
                                    Skip(
                                        url=document_url,
                                        reason=skips.TOO_OLD,
                                        detail=_why_old(
                                            posted, ages.stated(document_key, document_url)
                                        ),
                                        parent_url=canonical_url,
                                        depth=depth + 1,
                                        published=ages.stated(document_key, document_url),
                                    ),
                                )
                                continue

                            documents_seen.add(document_key)
                            aged_files.pop(document_key, None)

                            if scope_reason is not None:
                                outcome = Skip(
                                    url=document_url,
                                    reason=scope_reason,
                                )

                            elif (
                                documents_saved
                                >= config.assets.max_documents - reserved_files
                            ):
                                outcome = Skip(
                                    url=document_url,
                                    reason=skips.MAX_DOCUMENTS,
                                    detail=(
                                        "assets.max_documents is "
                                        f"{config.assets.max_documents}"
                                    ),
                                )

                            else:
                                await keep_file(document_url, document_key, page_record)
                                continue

                            outcome.parent_url = canonical_url
                            outcome.depth = depth + 1
                            failed_documents.append(outcome)

                            if outcome.reason == skips.MAX_DOCUMENTS:
                                turned_away[document_key] = (document_url, page_record, outcome)

            async def recheck(limit: int) -> None:
                """Look at earlier files again, until `limit` files are saved."""
                nonlocal old_files_left
                while (
                    recheck_files
                    and documents_saved < limit
                    and config.assets.download_documents
                ):
                    document_key, version = recheck_files.pop(0)
                    if not rules.in_scope(version.url, 0):
                        continue
                    if document_key in turned_away:
                        failed_documents.remove(turned_away.pop(document_key)[2])
                    elif document_key in documents_seen:
                        continue
                    elif document_key in aged_files and document_key not in doubted:
                        continue  # still linked, so still there
                    elif is_old(document_key, version):
                        if not old_files_left:
                            continue
                        old_files_left -= 1
                    documents_seen.add(document_key)
                    aged_files.pop(document_key, None)
                    # Only its depth and address are used, to describe the file.
                    parent = CrawledPage.from_dict(
                        {
                            **version.record,
                            "canonical_url": version.record.get("parent_url") or "",
                            "depth": max(0, int(version.record.get("depth") or 0) - 1),
                        }
                    )
                    posted = str((version.record.get("meta") or {}).get("published") or "")
                    await keep_file(version.url, document_key, parent, posted)

            # Earlier files get their share, then linked files that were turned
            # away for it, then earlier files again with whatever is left.
            await recheck(min(documents_saved + reserved_files, config.assets.max_documents))

            while turned_away and documents_saved < config.assets.max_documents:
                document_key = next(iter(turned_away))
                document_url, parent, skip = turned_away.pop(document_key)
                failed_documents.remove(skip)
                await keep_file(document_url, document_key, parent)

            await recheck(config.assets.max_documents)

            # Whatever the budget left no room for is recorded as skipped below.
            use_sitemap()

    except Exception as exc:
        errors.append(
            {
                "stage": "crawl",
                "error": repr(exc),
            }
        )

        log.exception(
            "Unexpected crawler error"
        )

    # Some items were captured before the list that shows their date was read.
    # Files last: an attachment takes the date of its notice.
    for page in sorted(pages, key=lambda page: page.meta.get("source") == "document"):
        if page.meta["dated"] and not page.meta["published"]:
            _stamp_day(page.meta, ages, True, [page.canonical_url, page.url])
            if not page.meta["published"] and ages.sections.is_item(page.parent_url):
                _stamp_day(page.meta, ages, True, [page.parent_url])

    for key, skip in [*aged.items(), *aged_files.items()]:
        skip.labels = titles.get(key, [])
        # The link itself often just says "View", so the longest.
        skip.title = max(skip.labels, key=len, default="")

    # What the frontier turned away, then whatever was still queued at the end.
    skipped_pages.extend(frontier.skipped())
    skipped_pages.extend(skip for url, skip in aged.items() if url not in written_canonical_urls)
    failed_documents.extend(aged_files.values())
    skipped_pages.extend(
        frontier.drain(
            skips.MAX_PAGES
            if pages_fetched >= config.max_pages
            else skips.CRAWL_STOPPED
        )
    )

    _write_jsonl(
        run_dir / "skipped_pages.jsonl",
        [skip.to_dict() for skip in skipped_pages],
    )

    _write_jsonl(
        run_dir / "failed_documents.jsonl",
        [skip.to_dict() for skip in failed_documents],
    )

    pages_jsonl = (
        run_dir
        / "pages.jsonl"
    )

    _write_jsonl(
        pages_jsonl,
        [
            {
                "page_id": page.page_id,
                "url": page.url,
                "canonical_url": (
                    page.canonical_url
                ),
                "status": page.status,
                "content_type": (
                    page.content_type
                ),
                "content_path": (
                    page.content_path
                ),
                "fetched_at": (
                    page.fetched_at
                ),
                "depth": page.depth,
                "links": page.links,
                "document_links": (
                    page.document_links
                ),
                "parent_url": (
                    page.parent_url
                ),
                "meta": page.meta,
            }
            for page in pages
        ],
    )

    finished_at = _utcnow()

    manifest = CrawlManifest(
        run_id=run_id,
        site=config.site,
        seeds=config.seeds,
        started_at=(
            started_at.isoformat()
        ),
        finished_at=(
            finished_at.isoformat()
        ),
        pages_fetched=pages_fetched,
        pages_written=pages_written,
        pages_skipped=pages_skipped,
        errors=errors,
        config=_config_to_dict(
            config
        ),
        assets_saved=assets_saved,
        documents_parsed=0,
        pages_skipped_by_reason=dict(
            Counter(skip.reason for skip in skipped_pages)
        ),
        documents_failed_by_reason=dict(
            Counter(skip.reason for skip in failed_documents)
        ),
    )

    pages_by_fetcher = dict(
        Counter(page.meta["fetcher"] for page in pages if "browser_reason" in page.meta)
    )

    manifest_path = (
        run_dir
        / "manifest.json"
    )

    # Written whole and last: a run without it did not finish, and is not used.
    partial_manifest = manifest_path.with_name("manifest.json.part")
    partial_manifest.write_text(
        json.dumps(
            {
                "run_id": manifest.run_id,
                "site": manifest.site,
                "seeds": manifest.seeds,
                "started_at": (
                    manifest.started_at
                ),
                "finished_at": (
                    manifest.finished_at
                ),
                "pages_fetched": (
                    manifest.pages_fetched
                ),
                "pages_written": (
                    manifest.pages_written
                ),
                "pages_skipped": (
                    manifest.pages_skipped
                ),
                "errors": manifest.errors,
                "config": manifest.config,
                "assets_saved": (
                    manifest.assets_saved
                ),
                "kind": "past" if only is not None else "quick" if quick else "full",
                "changes": {
                    "pages": {
                        "new": pages_new,
                        "changed": pages_changed,
                        "unchanged": pages_unchanged,
                    },
                    "files": {
                        status: file_changes[status]
                        for status in ("new", "changed", "unchanged")
                    },
                },
                "pages_by_fetcher": pages_by_fetcher,
                "sitemap_urls_found": sitemap_found,
                "documents_parsed": (
                    manifest.documents_parsed
                ),
                "pages_skipped_by_reason": (
                    manifest.pages_skipped_by_reason
                ),
                "documents_failed_by_reason": (
                    manifest.documents_failed_by_reason
                ),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    # Before the crawl is recorded as done, or a power cut could leave it done but empty.
    flush(partial_manifest)
    os.replace(partial_manifest, manifest_path)
    flush(run_dir)

    log.info(
        "Crawl complete: site=%s "
        "pages=%d new=%d changed=%d unchanged=%d "
        "documents=%d documents_failed=%d skipped_pages=%d "
        "errors=%d run=%s",
        config.site,
        pages_written,
        pages_new,
        pages_changed,
        pages_unchanged,
        documents_saved,
        len(failed_documents),
        len(skipped_pages),
        len(errors),
        run_dir,
    )

    return run_dir


def crawl(
    config: CrawlConfig,
    out_root: str | Path = "data",
    run_id: str | None = None,
    quick: bool = False,
    only: dict[str, str] | None = None,
) -> Path:
    """Synchronous CLI-compatible wrapper around the async crawler."""

    return asyncio.run(
        crawl_async(
            config=config,
            out_root=out_root,
            run_id=run_id,
            quick=quick,
            only=only,
        )
    )


def load_config(
    path: str | Path,
) -> CrawlConfig:
    """Load a CrawlConfig from YAML."""

    with Path(path).open(
        "r",
        encoding="utf-8",
    ) as handle:
        payload = (
            yaml.safe_load(handle)
            or {}
        )

    return CrawlConfig.from_dict(
        payload
    )
