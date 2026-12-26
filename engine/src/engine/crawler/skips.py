"""Why a URL did not end up in pages.jsonl or docs/.

A crawl that silently drops URLs cannot be audited: nobody can tell a page the
site does not have from one the crawler refused, failed, or never reached. So
every URL that is left out gets a `Skip` saying why, and the run writes them to
`skipped_pages.jsonl` and `failed_documents.jsonl` beside `pages.jsonl`.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

# robots.txt disallows it for our User-Agent.
ROBOTS = "robots"
# The server answered 4xx / 5xx (5xx and 429 only after the retries ran out).
HTTP_4XX = "http_4xx"
HTTP_5XX = "http_5xx"
# Bigger than fetch.max_bytes (pages) or fetch.max_asset_bytes (documents).
TOO_LARGE = "too_large"
# Outside allowed_domains, or ruled out by include/exclude patterns.
OFF_SCOPE = "off_scope"
# Only ever reached deeper than max_depth.
MAX_DEPTH = "max_depth"
# Not a URL the crawler can canonicalise.
INVALID_URL = "invalid_url"
# No usable response: network error, timeout, or the browser render failed.
FETCH_FAILED = "fetch_failed"
# Answered 200, but the page itself says it does not exist.
SOFT_404 = "soft_404"
# The JavaScript never filled the page in, even on a second, slower try.
EMPTY_RENDER = "empty_render"
# A bot challenge came back instead of the page. The crawler does not evade it.
BLOCKED = "blocked"
# A page link that turned out to serve something other than HTML.
NOT_HTML = "not_html"
# Its canonical URL was already captured from another address.
DUPLICATE = "duplicate"
# Captured before, but its address now leads somewhere else.
MOVED = "moved"
# Still queued when max_pages was reached.
MAX_PAGES = "max_pages"
# Linked after assets.max_documents files had been saved.
MAX_DOCUMENTS = "max_documents"
# A notice, news item or event from before recent.days.
TOO_OLD = "too_old"
# Still queued when the crawl stopped on an unexpected error.
CRAWL_STOPPED = "crawl_stopped"
# Fetched, but reading links from it or saving it to disk failed.
DISCOVER_FAILED = "discover_failed"
WRITE_FAILED = "write_failed"


def http_reason(status: int) -> str:
    """Map an HTTP error status to its skip reason."""

    return HTTP_5XX if status >= 500 else HTTP_4XX


@dataclass
class Skip:
    """One URL left out of the capture, and why."""

    url: str
    reason: str
    status: int = 0
    detail: str = ""
    # The page that linked to it, when known. Seeds have none.
    parent_url: str = ""
    depth: int | None = None
    # When it was posted, for one that is too old.
    published: str = ""
    # What the page that links to it calls it.
    title: str = ""
    # Everything any page has called it.
    labels: list[str] = field(default_factory=list)
    # Links found on a page that was not kept, so its menu is still followed.
    # For the crawl only; not written to the record.
    links: list[str] = field(default_factory=list, repr=False)

    def to_dict(self) -> dict:
        row = asdict(self)
        del row["links"]
        return row
