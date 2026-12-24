"""Judge a captured page: did it need a browser, and did the capture work?

Pure functions over HTML, with nothing site-specific in them. They exist because
an HTTP 200 proves very little on a JavaScript site: an app shell with no
content, a "page not found" drawn by the client and a bot challenge all come
back as successful responses.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from bs4 import BeautifulSoup, Comment

from engine.crawler import skips

# Elements whose text a reader never sees.
_INVISIBLE = ("script", "style", "noscript", "template", "head")

# Content that is legitimately not text: a gallery or a video page is not empty.
_MEDIA = ("img", "iframe", "video", "object", "embed", "canvas", "svg")

# Markup client-side frameworks leave in the served HTML. Even when the server
# renders the layout, these sites often load the real data in the browser.
_FRAMEWORK = re.compile(
    r"""id=["'](?:__next|__nuxt|___gatsby|root|app)["']"""
    r"""|<app-root|ng-version=|data-reactroot|data-server-rendered"""
    r"""|/_next/static/|/_nuxt/|self\.__next_f""",
    re.IGNORECASE,
)

_NOT_FOUND_HEADING = re.compile(
    r"^\W*(?:error\s*)?404\b"
    r"|\bpage\s+(?:was\s+|is\s+|could\s+)?not\s+(?:be\s+)?found\b"
    r"|^\W*not\s+found\W*$",
    re.IGNORECASE,
)

# Default error text of common frameworks; specific enough to match anywhere.
_NOT_FOUND_BODY = ("this page could not be found",)

_CHALLENGE_TITLE = re.compile(
    r"^\s*(?:just a moment|attention required|checking your browser|verifying you are human)",
    re.IGNORECASE,
)


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def _text(node) -> str:
    """Text of a node without scripts, styles or comments."""

    parts = [
        str(string)
        for string in node.find_all(string=True)
        if not isinstance(string, Comment)
        and not any(parent.name in _INVISIBLE for parent in string.parents)
    ]
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def visible_text(html: str) -> str:
    """The page's text as a reader could see it."""

    return _text(_soup(html))


def browser_reason(
    html: str,
    min_text_chars: int,
    wait_for: str = "",
    buttons: Iterable[str] = (),
) -> str:
    """Why plain HTML is not enough for this page, or "" if it looks complete.

    `wait_for` and `buttons` are the site's own selectors: content that should be
    there, and buttons that bring more of it.
    """

    if _FRAMEWORK.search(html):
        return "client_framework"

    soup = _soup(html)

    if len(_text(soup)) < min_text_chars:
        return "thin_html"

    if any(body.find("tr") is None for body in soup.find_all("tbody")):
        return "empty_table"

    if wait_for and soup.select_one(wait_for) is None:
        return "wait_for_missing"

    if any(selector and soup.select_one(selector) for selector in buttons):
        return "has_button"

    return ""


def page_problem(
    html: str,
    min_text_chars: int,
    not_found_markers: Iterable[str] = (),
) -> tuple[str, str]:
    """Return (skip reason, detail) for a page that must not be kept, else ("", "")."""

    soup = _soup(html)
    title = soup.title.get_text(" ", strip=True) if soup.title else ""

    if _CHALLENGE_TITLE.search(title):
        return skips.BLOCKED, f"bot challenge: {title[:80]}"

    text = _text(soup)
    lowered = text.lower()

    for marker in (*_NOT_FOUND_BODY, *not_found_markers):
        if marker.strip() and marker.lower() in lowered:
            return skips.SOFT_404, f"text contains {marker!r}"

    # A heading only counts when the page is short of content: an article about
    # broken links may well have "404" in a heading.
    if len(text) < 3000:
        headings = [title, *(h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2"]))]
        for heading in headings:
            if _NOT_FOUND_HEADING.search(heading):
                return skips.SOFT_404, f"heading {heading[:80]!r}"

    # A short page that still links somewhere is a splash page, not a failure.
    # Judging whether a page is too thin to be useful is Team B's job.
    has_links = any(
        not any(parent.name in _INVISIBLE for parent in anchor.parents)
        for anchor in soup.find_all("a", href=True)
    )
    if len(text) < min_text_chars and not has_links:
        return skips.EMPTY_RENDER, f"{len(text)} characters of text and no links"

    # Layout rendered, content did not.
    main = soup.find("main") or soup.find(attrs={"role": "main"})
    if (
        main is not None
        and len(_text(main)) < 20
        and main.find([*_MEDIA, "a", "form"]) is None
        and not soup.find("article")
    ):
        return skips.EMPTY_RENDER, "the main content area is empty"

    return "", ""


def gained_content(static_html: str, rendered_html: str) -> bool:
    """True when the browser produced clearly more text than the plain response."""

    before = len(visible_text(static_html))
    after = len(visible_text(rendered_html))
    return after - before > 200 and after > before * 1.2
