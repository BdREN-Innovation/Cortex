"""Capture a site: fetch pages and linked files, save the bytes, record what was found.

This stage deliberately produces no extracted text. It writes pages.jsonl —
one CrawledPage per captured page and per downloaded file — beside the bytes
those records point at, plus skipped_pages.jsonl and failed_documents.jsonl
saying why everything else was left out.

Raw HTML is preserved exactly as fetched. A normalized representation is used
only for page-change detection so volatile HTML such as scripts, comments,
nonces, and formatting differences do not create unnecessary change events.

Turning captured bytes into documents is engine extract, which Team B owns.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from bs4 import BeautifulSoup, Comment

from engine.contracts.documents import CrawlManifest, CrawledPage, make_doc_id
from engine.crawler import sitemap, skips
from engine.crawler.discover import discover, is_document_url
from engine.crawler.fetcher import FetchPolicy, Fetcher
from engine.crawler.frontier import Frontier, ScopeRules, canonicalize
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
    """Write dictionaries as one JSON object per line."""

    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(
                json.dumps(
                    record,
                    ensure_ascii=False,
                    default=str,
                )
                + "\n"
            )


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








def _document_filename(url: str, ordinal: int) -> str:
    """Create a safe filename for a downloaded document."""

    path = urlsplit(url).path
    name = Path(path).name

    if not name:
        name = f"document-{ordinal}.bin"

    name = _safe_filename(
        name,
        fallback=f"document-{ordinal}.bin",
    )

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


async def _download_document(
    fetcher: Fetcher,
    document_url: str,
    canonical_url: str,
    parent: CrawledPage,
    ordinal: int,
    docs_dir: Path,
) -> CrawledPage | Skip:
    """Download one linked file into docs/ and describe it as a CrawledPage.

    `content_path` is the file in docs/, and `parent_url` is the page that
    linked it: a file has no page of its own, so that is how a reader holding
    it finds their way back. Returns a Skip when the file was not saved.
    """

    asset = await fetcher.fetch_asset(document_url)

    if isinstance(asset, Skip):
        return asset

    subfolder = _document_subfolder(document_url)
    filename = _document_filename(document_url, ordinal)
    document_path = docs_dir / subfolder / filename

    try:
        document_path.parent.mkdir(parents=True, exist_ok=True)
        document_path.write_bytes(asset.content)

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
            "content_sha256": hashlib.sha256(asset.content).hexdigest(),
            "elapsed_ms": asset.elapsed_ms,
            "fetcher": "httpx",
            "final_url": asset.url,
        },
    )


def _sha256(value: str) -> str:
    """Return SHA-256 for a UTF-8 string."""

    return hashlib.sha256(
        value.encode(
            "utf-8",
            errors="replace",
        )
    ).hexdigest()


def _normalize_html_for_change_detection(html: str) -> str:
    """Create a stable representation of HTML for change detection.

    Raw HTML is never modified on disk.

    The normalized representation removes common volatile content that can
    change between requests even when the useful page itself has not changed.

    This is crawler-level change detection only. It is not semantic document
    extraction, which belongs to Team B.
    """

    try:
        soup = BeautifulSoup(
            html,
            "html.parser",
        )

        # Scripts/styles commonly contain timestamps, analytics identifiers,
        # generated bundles, session information, and other volatile values.
        for tag in soup.find_all(
            [
                "script",
                "style",
                "noscript",
            ]
        ):
            tag.decompose()

        # HTML comments can contain build timestamps or server-side debug data.
        for comment in soup.find_all(
            string=lambda value: isinstance(
                value,
                Comment,
            )
        ):
            comment.extract()

        # Remove attributes that are commonly generated per request/session.
        volatile_attributes = {
            "nonce",
            "integrity",
            "crossorigin",
        }

        for tag in soup.find_all(True):
            for attribute in list(
                tag.attrs.keys()
            ):
                attribute_lower = (
                    attribute.lower()
                )

                if (
                    attribute_lower
                    in volatile_attributes
                ):
                    del tag.attrs[attribute]

                    continue

                # Framework-generated IDs frequently change without the
                # actual page content changing.
                if attribute_lower in {
                    "data-reactid",
                    "data-reactroot",
                }:
                    del tag.attrs[attribute]

        normalized = str(soup)

        # Whitespace differences caused by rendering/template formatting
        # should not count as content changes.
        normalized = re.sub(
            r">\s+<",
            "><",
            normalized,
        )

        normalized = re.sub(
            r"\s+",
            " ",
            normalized,
        )

        return normalized.strip()

    except Exception as exc:
        log.warning(
            "HTML normalization failed; "
            "using whitespace normalization only: %s",
            exc,
        )

        return re.sub(
            r"\s+",
            " ",
            html,
        ).strip()


def _raw_content_hash(html: str) -> str:
    """Hash the exact raw HTML."""

    return _sha256(html)


def _normalized_content_hash(html: str) -> str:
    """Hash normalized HTML for change detection."""

    normalized = (
        _normalize_html_for_change_detection(
            html
        )
    )

    return _sha256(normalized)


def _load_previous_page_hashes(
    out_root: str | Path,
    site: str,
    current_run_id: str,
) -> dict[str, str]:
    """Load normalized hashes from the latest useful previous crawl.

    If the previous run predates normalized hashing, its saved raw HTML is
    loaded and normalized on the fly. This lets existing crawl data become
    the baseline without requiring another full reset crawl.
    """

    site_dir = (
        Path(out_root)
        / "sites"
        / site
    )

    if not site_dir.exists():
        return {}

    try:
        previous_runs = sorted(
            (
                path
                for path in site_dir.iterdir()
                if path.is_dir()
                and path.name != current_run_id
            ),
            key=lambda path: path.name,
            reverse=True,
        )

    except OSError as exc:
        log.warning(
            "Could not inspect previous runs "
            "for site %s: %s",
            site,
            exc,
        )

        return {}

    for previous_run in previous_runs:
        pages_path = (
            previous_run
            / "pages.jsonl"
        )

        if not pages_path.exists():
            continue

        hashes: dict[str, str] = {}

        try:
            with pages_path.open(
                "r",
                encoding="utf-8",
            ) as handle:

                for line in handle:
                    line = line.strip()

                    if not line:
                        continue

                    try:
                        record = json.loads(
                            line
                        )

                    except json.JSONDecodeError:
                        continue

                    canonical_url = (
                        record.get(
                            "canonical_url"
                        )
                    )

                    if not canonical_url:
                        continue

                    # Downloaded files have rows too, but no HTML to compare.
                    if "html" not in str(
                        record.get("content_type") or "text/html"
                    ):
                        continue

                    try:
                        canonical_key = (
                            canonicalize(
                                str(
                                    canonical_url
                                )
                            )
                        )

                    except ValueError:
                        continue

                    meta = (
                        record.get("meta")
                        or {}
                    )

                    # Preferred path: previous run already has normalized
                    # change-detection hashes.
                    normalized_hash = (
                        meta.get(
                            "normalized_content_sha256"
                        )
                    )

                    if normalized_hash:
                        hashes[
                            canonical_key
                        ] = str(
                            normalized_hash
                        )

                        continue

                    # Compatibility path for our previous implementation:
                    # derive a normalized hash from saved raw HTML.
                    content_path = (
                        record.get(
                            "content_path"
                        )
                    )

                    if not content_path:
                        continue

                    raw_html_path = (
                        previous_run
                        / str(content_path)
                    )

                    if not raw_html_path.exists():
                        continue

                    try:
                        previous_html = (
                            raw_html_path.read_text(
                                encoding="utf-8",
                                errors="replace",
                            )
                        )

                    except OSError:
                        continue

                    hashes[
                        canonical_key
                    ] = (
                        _normalized_content_hash(
                            previous_html
                        )
                    )

        except OSError as exc:
            log.warning(
                "Could not read previous crawl %s: %s",
                pages_path,
                exc,
            )

            continue

        if hashes:
            log.info(
                "Loaded %d normalized page hashes "
                "from previous run %s",
                len(hashes),
                previous_run.name,
            )

            return hashes

    log.info(
        "No previous page hashes found "
        "for site %s",
        site,
    )

    return {}


def _page_address(canonical_tag: str, page_url: str, rules: ScopeRules) -> str:
    """Which address identifies a page: its canonical tag, unless that is a mistake.

    Many sites put one fixed canonical tag in a shared template, naming the home
    page or a development host. Believing it would make every page a duplicate of
    the first.
    """

    if not canonical_tag or urlsplit(page_url).fragment:
        return page_url

    if rules.out_of_scope_reason(canonical_tag, 0) is not None:
        return page_url

    names_home = urlsplit(canonical_tag).path in {"", "/"} and not urlsplit(canonical_tag).query
    is_home = urlsplit(page_url).path in {"", "/", "/index.html", "/index.php", "/home"}

    return page_url if names_home and not is_home else canonical_tag


async def crawl_async(
    config: CrawlConfig,
    out_root: str | Path = "data",
    run_id: str | None = None,
) -> Path:
    """Capture one site asynchronously and write its crawl artifacts."""

    if not config.seeds:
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

    previous_page_hashes = (
        _load_previous_page_hashes(
            out_root=out_root,
            site=config.site,
            current_run_id=run_id,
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
                    )

                except Exception as exc:
                    errors.append({"stage": "sitemap", "error": repr(exc)})
                    log.exception("Failed to read the sitemap")

            sitemap_found = len(sitemap_urls)

            def use_sitemap() -> None:
                """Queue the sitemap's pages. Linked files keep their own route."""
                while sitemap_urls:
                    url = sitemap_urls.pop(0)
                    if not is_document_url(url):
                        frontier.add(url, 1, parent_url="sitemap")

            while pages_fetched < config.max_pages:
                if not frontier:
                    use_sitemap()

                if not frontier:
                    break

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

                while (
                    frontier
                    and len(batch)
                    < batch_size
                ):
                    batch.append(
                        frontier.pop()
                    )

                if not batch:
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
                    if isinstance(result, Skip):
                        pages_skipped += 1

                        result.parent_url = frontier.parent_of(
                            batch_url
                        )
                        result.depth = depth

                        skipped_pages.append(result)

                        frontier.add_links(batch_url, result.links, depth)

                        continue

                    raw_page = result

                    if raw_page.url != batch_url:
                        # Redirected. The content belongs to the final address,
                        # which may be one this crawl must not capture.
                        scope_reason = rules.out_of_scope_reason(raw_page.url, depth)

                        if scope_reason is not None:
                            pages_skipped += 1
                            skip_page(
                                batch_url, depth, scope_reason, f"redirected to {raw_page.url}"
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

                    if canonical_url in written_canonical_urls:
                        pages_skipped += 1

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
                            frontier.add_links(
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

                    raw_hash = _raw_content_hash(
                        raw_page.html
                    )

                    normalized_hash = (
                        _normalized_content_hash(
                            raw_page.html
                        )
                    )

                    previous_normalized_hash = (
                        previous_page_hashes.get(
                            canonical_url
                        )
                    )

                    if previous_normalized_hash is None:
                        change_status = "new"

                    elif previous_normalized_hash == normalized_hash:
                        change_status = "unchanged"

                    else:
                        change_status = "changed"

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
                        # Raw bytes/content remain untouched for downstream.
                        html_path.write_text(
                            raw_page.html,
                            encoding="utf-8",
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

                            # Kept for compatibility with the first
                            # change-detection implementation.
                            "content_sha256": (
                                raw_hash
                            ),

                            "raw_content_sha256": (
                                raw_hash
                            ),

                            "normalized_content_sha256": (
                                normalized_hash
                            ),

                            "change_status": (
                                change_status
                            ),
                        },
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
                        "Normalized change status: "
                        "%s -> %s",
                        canonical_url,
                        change_status,
                    )

                    try:
                        frontier.add_links(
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

                            if document_key in documents_seen:
                                continue

                            documents_seen.add(document_key)

                            outcome: CrawledPage | Skip

                            scope_reason = rules.out_of_scope_reason(
                                document_url,
                                0,
                            )

                            if scope_reason is not None:
                                outcome = Skip(
                                    url=document_url,
                                    reason=scope_reason,
                                )

                            elif (
                                documents_saved
                                >= config.assets.max_documents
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
                                try:
                                    outcome = await _download_document(
                                        fetcher,
                                        document_url,
                                        document_key,
                                        page_record,
                                        documents_saved + 1,
                                        docs_dir,
                                    )

                                except Exception as exc:
                                    log.exception(
                                        "Failed to fetch "
                                        "document %s",
                                        document_url,
                                    )

                                    outcome = Skip(
                                        url=document_url,
                                        reason=skips.FETCH_FAILED,
                                        detail=repr(exc),
                                    )

                            if isinstance(outcome, Skip):
                                outcome.parent_url = canonical_url
                                outcome.depth = depth + 1

                                failed_documents.append(outcome)

                                if outcome.reason in (
                                    skips.FETCH_FAILED,
                                    skips.WRITE_FAILED,
                                ):
                                    errors.append(
                                        {
                                            "url": document_url,
                                            "stage": (
                                                "fetch_document"
                                                if outcome.reason
                                                == skips.FETCH_FAILED
                                                else "write_document"
                                            ),
                                            "error": outcome.detail,
                                        }
                                    )

                                continue

                            documents_saved += 1

                            assets_saved[
                                document_url
                            ] = outcome.content_path

                            # The row goes in straight after the download,
                            # next to the page that linked the file.
                            pages.append(outcome)

                            log.info(
                                "Saved document %s -> %s",
                                document_url,
                                outcome.content_path,
                            )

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

    # What the frontier turned away, then whatever was still queued at the end.
    skipped_pages.extend(frontier.skipped())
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

    manifest_path.write_text(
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
) -> Path:
    """Synchronous CLI-compatible wrapper around the async crawler."""

    return asyncio.run(
        crawl_async(
            config=config,
            out_root=out_root,
            run_id=run_id,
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
