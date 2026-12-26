"""Read the site's own list of its pages: robots.txt `Sitemap:` lines and /sitemap.xml.

A sitemap finds pages that nothing links to, or that are only reachable through
JavaScript. Every request goes through the Fetcher, so robots.txt and the rate
limit apply here too.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import html
import logging
import re
import zlib
from collections import deque
from urllib.parse import urlsplit

from engine.crawler.skips import Skip

log = logging.getLogger(__name__)

_LOC = re.compile(r"<(?:\w+:)?loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</(?:\w+:)?loc>", re.S)
_ENTRY = re.compile(r"<(?:\w+:)?url>(.*?)</(?:\w+:)?url>", re.S)
_LASTMOD = re.compile(r"<(?:\w+:)?lastmod>\s*(?:<!\[CDATA\[)?\s*(\d{4}-\d\d-\d\d)")
_MAX_BYTES = 50_000_000


def _text(content: bytes) -> str:
    if content[:2] == b"\x1f\x8b":
        # Bounded, so a small file cannot unpack into all of memory.
        content = zlib.decompressobj(wbits=31).decompress(content, _MAX_BYTES)

    text = content.decode("utf-8", errors="replace")
    # Image sitemaps nest <image:loc>, which is a picture and not a page.
    text = re.sub(r"<image:image>.*?</image:image>", "", text, flags=re.S)
    return text


def parse(content: bytes) -> tuple[bool, list[str]]:
    """Return (is this an index of sitemaps, the URLs it lists)."""

    text = _text(content)
    return "<sitemapindex" in text, [html.unescape(url) for url in _LOC.findall(text)]


def last_changes(content: bytes) -> dict[str, str]:
    """The day each listed page was last changed, where the sitemap says so."""

    days = {}
    for entry in _ENTRY.findall(_text(content)):
        address, day = _LOC.search(entry), _LASTMOD.search(entry)
        if address and day:
            days[html.unescape(address[1])] = day[1]
    return days


async def collect(
    fetcher,
    seeds: list[str],
    in_scope,
    *,
    max_files: int,
    max_urls: int,
    changed: dict[str, str] | None = None,
) -> list[str]:
    """Return the page URLs listed by the sitemaps of the seeds' hosts.

    `changed` is filled with the day each was last changed, where given.
    """

    queue: deque[str] = deque()

    for origin in dict.fromkeys("{0.scheme}://{0.netloc}".format(urlsplit(s)) for s in seeds):
        queue.extend(await fetcher.declared_sitemaps(origin) or [f"{origin}/sitemap.xml"])

    seen: set[str] = set()
    pages: dict[str, None] = {}

    while queue and len(seen) < max_files and len(pages) < max_urls:
        url = queue.popleft()

        if url in seen or not in_scope(url):
            continue
        seen.add(url)

        asset = await fetcher.fetch_asset(url)
        if isinstance(asset, Skip):
            continue

        try:
            is_index, urls = parse(asset.content)
        except zlib.error:
            log.warning("Unreadable sitemap: %s", url)
            continue

        if is_index:
            queue.extend(urls)
        else:
            pages.update(dict.fromkeys(urls))
            if changed is not None:
                changed.update(last_changes(asset.content))

    return list(pages)[:max_urls]
