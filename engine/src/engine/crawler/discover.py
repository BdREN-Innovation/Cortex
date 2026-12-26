"""What else is on this page: links and linked files.

This module performs structural HTML discovery only.
TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from engine.crawler import recency

# Linked files worth pulling down.
DOCUMENT_EXTENSIONS = (
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".pptx",
    ".csv",
)

# Navigation written as JavaScript: location.href = '...', window.open('...').
_SCRIPT_LINK = re.compile(
    r"""(?:location(?:\.href)?\s*=|location\.(?:assign|replace)\(|window\.open\()"""
    r"""\s*["']([^"']+)["']"""
)


@dataclass
class Discovered:
    """Everything structural one page tells us. No prose, by design."""

    links: list[str] = field(default_factory=list)
    document_links: list[str] = field(default_factory=list)
    # What the page says about each linked file: the link's words, and those of
    # the table row or list item around it. A file's own name is often a hash.
    document_labels: dict[str, str] = field(default_factory=dict)
    # The date shown beside each link, and the page's own, as 2026-12-05.
    link_dates: dict[str, str] = field(default_factory=dict)
    published: str = ""
    # What the page's list entry about each link says, for links of any kind.
    link_titles: dict[str, str] = field(default_factory=dict)
    # The page's own title and main heading.
    heading: str = ""
    canonical_url: str = ""
    lang: str = "en"


def is_document_url(url: str) -> bool:
    """Return True when the URL points to a supported document type."""
    path = urlsplit(url).path.lower()
    return path.endswith(DOCUMENT_EXTENSIONS)


def _candidate_links(soup: BeautifulSoup) -> list[str]:
    """Every address the page can send a visitor to, in document order."""

    found: list[str] = []

    for tag in soup.find_all(True):
        if tag.name == "a" and isinstance(tag.get("href"), str):
            found.append(tag["href"])

        if isinstance(tag.get("data-href"), str):
            found.append(tag["data-href"])

        for attribute in ("onclick", "href"):
            if isinstance(tag.get(attribute), str):
                found.extend(_SCRIPT_LINK.findall(tag[attribute]))

    return found


def _document_labels(soup: BeautifulSoup, base_url: str) -> dict[str, str]:
    labels: dict[str, list[str]] = {}

    for tag in soup.find_all("a", href=True):
        address = urljoin(base_url, tag["href"].strip())
        if not is_document_url(address):
            continue
        row = tag.find_parent(["tr", "li"])
        words = labels.setdefault(address, [])
        for part in (tag, row):
            text = part.get_text(" ", strip=True)[:200] if part else ""
            if text and text not in words:
                words.append(text)

    return {address: " | ".join(words)[:400] for address, words in labels.items()}


def discover(html: str, url: str) -> Discovered:
    """Read a page for links, documents, canonical URL and language.

    This function does not extract page text.
    """
    soup = BeautifulSoup(html, "html.parser")

    links: list[str] = []
    document_links: list[str] = []

    seen_links: set[str] = set()
    seen_documents: set[str] = set()

    # Single-page apps often set <base href="/">, which every relative link on
    # the page is resolved against.
    base_tag = soup.find("base", href=True)
    base_url = urljoin(url, base_tag["href"].strip()) if base_tag else url

    for href in _candidate_links(soup):
        href = href.strip()

        if not href:
            continue

        # Ignore links that cannot lead to crawlable web resources.
        lowered = href.lower()

        if (
            lowered.startswith("mailto:")
            or lowered.startswith("tel:")
            or lowered.startswith("javascript:")
        ):
            continue

        absolute_url = urljoin(base_url, href)

        # Only HTTP(S) URLs should enter the crawler.
        scheme = urlsplit(absolute_url).scheme.lower()

        if scheme not in {"http", "https"}:
            continue

        if is_document_url(absolute_url):
            if absolute_url not in seen_documents:
                seen_documents.add(absolute_url)
                document_links.append(absolute_url)
        else:
            # Keep normal links exactly as they appeared in the HTML, unless
            # only <base> can resolve them.
            if base_tag:
                href = absolute_url

            if href not in seen_links:
                seen_links.add(href)
                links.append(href)

    # Find <link rel="canonical" href="...">
    canonical_url = ""

    canonical_tag = soup.find(
        "link",
        rel=lambda value: (
            value
            and (
                "canonical" in value
                if isinstance(value, str)
                else "canonical" in value
            )
        ),
    )

    if canonical_tag:
        href = canonical_tag.get("href")

        if isinstance(href, str) and href.strip():
            canonical_url = urljoin(url, href.strip())

    # Read language from <html lang="...">.
    lang = "en"

    html_tag = soup.find("html")

    if html_tag:
        html_lang = html_tag.get("lang")

        if isinstance(html_lang, str) and html_lang.strip():
            lang = html_lang.strip()

    headings = [soup.title, soup.find("h1")]

    published = recency.page_date(soup)
    dates, titles = recency.read_links(soup, base_url)

    return Discovered(
        link_dates={address: day.isoformat() for address, day in dates.items()},
        link_titles=titles,
        published=published.isoformat() if published else "",
        links=links,
        document_links=document_links,
        document_labels=_document_labels(soup, base_url),
        heading=" | ".join(h.get_text(" ", strip=True)[:200] for h in headings if h),
        canonical_url=canonical_url,
        lang=lang,
    )
