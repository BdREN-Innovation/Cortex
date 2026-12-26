"""What a website calls each file it links to, so that a reader can find it there.

The address seldom tells: `1782705551_6a41ed8fac861.pdf` is "Study Leave Form" on
the page. Nor does the link, which often says just "Download". Then the row or the
card it is in has the name.

TEAM B OWNS THIS FILE.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, Tag

from engine.crawler.discover import is_document_url
from engine.crawler.frontier import canonicalize

LONGEST = 200
_HEADINGS = ["h1", "h2", "h3", "h4", "h5", "h6"]
_NOT_A_CARD = {"html", "body", "header", "footer", "nav", "table", "tbody", "ul", "ol"}

_NUMBER = re.compile(r"\d+(?:st|nd|rd|th|kb|mb)?")

# What buttons, dates and columns of numbers consist of. They name nothing.
_EMPTY = set(
    "download downloads view preview open read more see show details detail full page click here "
    "notice notices news event events doi home file files link attachment attachments go back "
    "pdf doc docx xls xlsx ppt pptx word excel new get the "
    "to a an and in for of date published posted on by size kb mb am pm no sl vol volume issue "
    "january february march april may june july august september october november december "
    "jan feb mar apr jun jul aug sep sept oct nov dec "
    "নোটিশ বিজ্ঞপ্তি ডাউনলোড করুন দেখুন বিস্তারিত এখানে ক্লিক ফাইল প্রিভিউ আরও পড়ুন সংযুক্তি লিংক "
    "জানুয়ারি ফেব্রুয়ারি মার্চ এপ্রিল মে জুন জুলাই আগস্ট সেপ্টেম্বর অক্টোবর নভেম্বর "
    "ডিসেম্বর".split()
)


def _words(text: str) -> list[str]:
    """The words that say something. Bangla vowel signs belong to the word."""
    words = re.findall(r"[^\W_][\w\u0980-\u09ff]*", text.lower())
    return [w for w in words if len(w) > 1 and w not in _EMPTY and not _NUMBER.fullmatch(w)]


def _telling(text: str) -> int:
    return len(_words(text))


def _text(tag: Tag) -> str:
    """The text of a part of a page, without its buttons."""
    buttons = {id(a) for a in tag.find_all(["a", "button"]) if not _telling(a.get_text(" "))}
    words = [
        word
        for string in tag.find_all(string=lambda string: not isinstance(string, Comment))
        if not any(id(parent) in buttons for parent in string.parents)
        for word in string.split()
    ]
    text = re.sub(r"^(?:\d{1,3}|[০-৯]{1,3})\s*[.)।]\s+(?=\D)", "", " ".join(words))
    return text if len(text) <= LONGEST else text[: LONGEST - 1].rstrip() + "…"


def _heading_in(place: Tag) -> str:
    texts = map(_text, place.find_all(_HEADINGS))
    # Not "Abstract:".
    return next((text for text in texts if _telling(text) and not text.endswith(":")), "")


def _first_text(place: Tag, words: int = 1) -> str:
    """The first text that says something, in at least so many words."""
    for tag in [place, *place.find_all(True)]:
        if any(string.strip() for string in tag.find_all(string=True, recursive=False)):
            if _telling(text := _text(tag)) >= words:
                return text
    return ""


def _about(said: str, more: str) -> str:
    """"Syllabus" of what? What is around the link says."""
    if not said or not more or said in more:
        return more or said
    return f"{said} – {more}"


def _column(cell: Tag) -> str:
    """What the first row of the table says above a cell."""
    top = cell.find_parent("table")
    names = top.find("tr").find_all(["td", "th"], recursive=False) if top else []
    place = len(cell.find_previous_siblings(["td", "th"]))
    name = _text(names[place]) if place < len(names) and names[place] is not cell else ""
    return name if _telling(name) else ""


def _name_in_row(link: Tag, row: Tag, said: str, shared: Callable[[Tag], bool]) -> str:
    if shared(row):
        # The row is about several files, so what is nearest to the link counts.
        cell = link.find_parent(["td", "th"])
        if cell and row in cell.parents and not shared(cell):
            near = _heading_in(cell) or _first_text(cell)
            if _telling(near) > 1:
                return near
            near = near or _column(cell)
        else:
            near = said
            for before in link.previous_siblings:
                text = before.get_text(" ") if isinstance(before, Tag) else str(before)
                if _telling(text):
                    near = near or " ".join(text.split())
                    break
        return _about(near, _first_text(row)) if cell else near

    name = _heading_in(row) or _first_text(row)
    if _telling(name) == 1:
        cells = [text for text in map(_text, row.find_all("td")) if name not in text]
        most = max(cells, key=_telling, default="")
        if _telling(most) > 1:
            name = _about(name, most)
    return name if said in name else _about(said, name)


def _name(link: Tag, shared: Callable[[Tag], bool]) -> tuple[int, str]:
    """(how sure it is, the name)."""
    said = _heading_in(link) or _first_text(link)
    if _telling(said) > 1:
        return 4, said

    row = link.find_parent(["tr", "li"])
    if row and not row.find("li") and (name := _name_in_row(link, row, said, shared)) != said:
        return 2, name

    # The smallest part of the page around the link that says something, as long as it
    # is about this file alone. Text that is no heading takes more to be a name.
    for card in link.parents:
        if card.name in _NOT_A_CARD or card.name == "[document]" or shared(card):
            break
        if name := _heading_in(card) or _first_text(card, words=2):
            if name != said:
                return 3, _about(said, name)
    return 1, said


def file_names(
    html: str, url: str, also: Collection[str] = ()
) -> dict[str, list[tuple[int, str]]]:
    """Each file a page links to, with (how sure it is, the name) of every link that
    has one for it.

    `also` has the files whose address does not look like one: `/file.php?id=12`.
    """
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "template"]):
        tag.decompose()
    base = soup.find("base", href=True)
    base_url = urljoin(url, base["href"].strip()) if base else url

    links: list[tuple[Tag, str]] = []
    inside: dict[int, set[str]] = {}  # the files each part of the page links to
    for link in soup.find_all("a", href=True):
        try:
            address = urljoin(base_url, link["href"].strip())
            file = canonicalize(address)
        except ValueError:
            continue
        if not is_document_url(address) and file not in also:
            continue
        for part in link.parents:
            inside.setdefault(id(part), set()).add(file)
        # With a #page=254 it names what is on that page, not the file.
        if not urlsplit(address).fragment:
            links.append((link, file))

    names: dict[str, list[tuple[int, str]]] = {}
    for link, file in links:
        found = _name(link, lambda part: len(inside.get(id(part), ())) > 1)
        known = names.setdefault(file, [])
        if found[1] and found not in known:
            known.append(found)
    return names


@dataclass(frozen=True)
class Named:
    name: str
    sure: int
    page: str  # that has the link
    current: bool  # whether the page had it when it was last captured


def best(found: Iterable[Named]) -> Named | None:
    """The name to use. The same whatever order the pages were crawled in."""

    def rank(one: Named) -> tuple:
        whole = one.sure > 1 and not one.name.endswith(("...", "…"))
        return whole, one.current, one.sure, -len(one.page), one.page, one.name

    ranked = sorted((one for one in found if one.name), key=rank, reverse=True)
    if not ranked:
        return None
    # Rows with little in common are each about something else, such as the papers of
    # a journal that is one file.
    rows = [set(_words(one.name)) for one in ranked if one.sure == ranked[0].sure == 2]
    if any(2 * len(rows[0] & other) < min(len(rows[0]), len(other)) for other in rows[1:]):
        return None
    return ranked[0]


def name_in_address(url: str) -> str:
    """The name of a file that no page names."""
    parts = urlsplit(url)
    return unquote(PurePosixPath(parts.path).name) or parts.netloc
