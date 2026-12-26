"""How old a notice, news item or event is, so that a crawl can leave old ones out.

Most of a university site's files are notices nobody asks about any more: 973 of
the 1,138 files of cuet.ac.bd, of which 52 were from the last month. Only these
dated items have an age limit. A fee table, form or department page is as useful
in its third year as in its first, so everything else is captured whatever its age.

An item without a date anywhere is kept: a crawl must not lose a new notice
because a site does not say when it was posted.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag

# ── reading dates ──────────────────────────────────────────────────────────
_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            "jan january জানুয়ারি জানুয়ারী",
            "feb february ফেব্রুয়ারি ফেব্রুয়ারী",
            "mar march মার্চ", "apr april এপ্রিল", "may মে", "jun june জুন",
            "jul july জুলাই", "aug august আগস্ট আগষ্ট",
            "sep sept september সেপ্টেম্বর", "oct october অক্টোবর", "nov november নভেম্বর",
            "dec december ডিসেম্বর",
        ),
        start=1,
    )
    for name in unicodedata.normalize("NFC", names).split()
}
_MONTH = "(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")(?![^\W\d_])\.?"
# Not " - ", which stands between two dates: 10 Jan - 12 Jan 2027.
_SEP = r"(?:\s*,\s*|\s+|\.\s+|[-./])"
# Two digits may also be a time or the next day: 24 Dec, 10:30 / 24 Dec, 10 AM.
_YEAR = (
    r"(\d{4}(?!\d)|\d{2}(?!\d|\s*(?::|\.\d|[ap]\.?m\b|[-–]\s*\d|(?:st|nd|rd|th)\b|[-–]?\s*"
    + _MONTH.replace("(", "(?:", 1)
    + ")))"
)
_NTH = r"(?:\s?(?:st|nd|rd|th))?"
_DATE = re.compile(
    r"(?<!\d)(?P<iso>(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d))"
    r"|(?<!\d)(?P<numbers>(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})(?!\d))"
    rf"|(?<!\d)(?P<day_first>(\d{{1,2}}){_NTH}{_SEP}{_MONTH}{_SEP}{_YEAR})"
    rf"|(?<![^\W\d_])(?P<month_first>{_MONTH}{_SEP}(\d{{1,2}}){_NTH}[\s,]+(\d{{4}})(?!\d))",
    re.IGNORECASE,
)
# What may stand beside a date that says when something was posted.
_LABEL = re.compile(
    r"\b(?:publish(?:ed)?|post(?:ed)?|updated?|issued?|upload(?:ed)?|dated?|time|on|at|by|admin|"
    r"[ap]m|(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?)\b"
    r"|প্রকাশের|প্রকাশিত|প্রকাশ|তারিখ",
    re.IGNORECASE,
)
_PUBLISHED = re.compile(
    r"(?:publish(?:ed)?|post(?:ed)?|issued?|upload(?:ed)?)(?:\s+(?:date|on|at))?\s*[:\-–|]?\s*$"
    r"|(?:প্রকাশের তারিখ|প্রকাশিত|প্রকাশকাল)\s*[:\-–|]?\s*$",
    re.IGNORECASE,
)


def _plain(text: str) -> str:
    """The text with Bangla digits written as 0-9."""

    text = unicodedata.normalize("NFC", text)
    return "".join(str(unicodedata.digit(c)) if c.isdecimal() else c for c in text)


def _date(year: int, month: int, day: int) -> date | None:
    try:
        found = date(year + 2000 if year < 100 else year, month, day)
    except ValueError:
        return None
    return found if 1990 <= found.year <= 2100 else None


def _read(match: re.Match) -> date | None:
    groups = [group for group in match.groups()[1:] if group is not None]
    kind = match.lastgroup
    parts = [part for part in groups if part != match[kind]]

    if kind == "iso":
        year, month, day = map(int, parts)
        return _date(year, month, day)
    if kind == "numbers":
        first, second, year = map(int, parts)
        # 03/04/2026 is 3 April here and 4 March elsewhere. The later one, as the
        # item may then be kept too long but is never left out too early.
        readings = _date(year, second, first), _date(year, first, second)
        return max(filter(None, readings), default=None)
    if kind == "day_first":
        day, month, year = parts
    else:
        month, day, year = parts
    if len(year) == 2 and not 15 <= int(year) <= 40:
        return None
    return _date(int(year), _MONTHS[month.lower().rstrip(".")], int(day))


def dates_in(text: str) -> list[date]:
    """Every full date in a text, in order."""

    return [found for match in _DATE.finditer(_plain(text)) if (found := _read(match))]


def parse_day(value: object) -> date | None:
    """The day of a machine-readable time, such as 2026-12-05T10:12:33+00:00."""

    match = re.match(r"\s*(\d{4})-(\d\d)-(\d\d)", str(value or ""))
    return _date(*map(int, match.groups())) if match else None


def _posted(text: str, in_link: bool) -> date | None:
    """The date a text consists of. A date within a title says what the item is
    about ("Exam of 15 November 2026"), not when it was posted."""

    text = _plain(text)
    found = dates_in(text)
    if len(found) != 1:
        return None
    rest = re.sub(r"[\W\d_]+", "", _LABEL.sub(" ", _DATE.sub(" ", text)))
    return found[0] if len(rest) <= (0 if in_link else 8) else None


# ── what has an age ────────────────────────────────────────────────────────
_WORDS = (
    r"notices? noticeboards? news newsroom newsletters? events? announcements? circulars? tenders? "
    r"press blogs? bulletins? happenings? office[-_\s]orders? নোটিশ বিজ্ঞপ্তি সংবাদ খবর "
    # Not post-graduate, post-doc or post-office.
    r"posts?(?![-_\s]?(?:grad|doc|master|office|code))"
).split()
# Beside those words they still name a list: /latest-news, /student-notices,
# /notice-details. Any other word names a subject: /university-press.
_LISTING = (
    r"all|latest|recent|upcoming|past|current|important|boards?|lists?|archives?|releases?|"
    r"details?|and|page|category|categories|index|html?|php|aspx?|more|views?|show|single|center|"
    r"corner|section|academic|exam|exams|examination|admission|office|official|general|students?|"
    r"departments?|departmental|undergraduate|graduate|postgraduate|scholarship|job|jobs|career|"
    r"others?|(?:19|20)\d\d"
)
_PAGE_NUMBER = re.compile(r"/page/(\d+)/?$")


class Sections:
    """Tells the notices, news and events of a site from its other pages."""

    def __init__(self, extra: list[str] | None = None):
        words = "|".join([*_WORDS, *(re.escape(word) for word in extra or [])])
        # Whole words, so that "eventually" is not one.
        self._word = re.compile(rf"(?<![^\W\d_])(?:{words})(?![^\W\d_])", re.IGNORECASE)
        self._listing = re.compile(rf"(?<![^\W_])(?:{_LISTING})(?![^\W_])", re.IGNORECASE)

    @staticmethod
    def _steps(url: str) -> list[str]:
        return [step for step in unquote(urlsplit(url).path).split("/") if step]

    def _is_generic(self, step: str) -> bool:
        return not re.search(r"[^\W_]", self._listing.sub("", self._word.sub("", step)))

    def _names_section(self, step: str) -> bool:
        return bool(self._word.search(step)) and self._is_generic(step)

    def covers(self, url: str) -> bool:
        """Is the address in a section of dated items (the list itself included)?"""

        # /notices is one, /how-to-read-a-notice is a page like any other.
        return any(self._names_section(step) for step in self._steps(url))

    def is_item(self, url: str) -> bool:
        """Is the address that of one notice, news item or event?

        A list with a name of its own, such as /notices/noc, looks like one too.
        So this alone is no reason to leave a page out: it takes a date.
        """

        parts = urlsplit(url)
        steps = self._steps(url)
        if not steps or page_number(url)[1] is not None:
            return False
        if _blog_address(parts.path):
            return True
        if not self.covers(url):
            return False
        if re.search(r"(?:^|/)(?:category|categories|tag|tags|type|author)/", parts.path):
            return False
        if self._is_generic(steps[-1]):
            # /notice-details?id=12 is one item, /notices?type=exam still a list.
            return any(self._names_one(key, value) for key, value in parse_qsl(parts.query))
        return True

    def _names_one(self, key: str, value: str) -> bool:
        if re.match(r"(?:cat|category|type|dept|department|page|menu|section)", key, re.IGNORECASE):
            return False
        if re.fullmatch(r"\w*id|slug", key, re.IGNORECASE):
            return True
        return value.isdigit() and self._names_section(key)

    def is_surely_one(self, url: str) -> bool:
        """An item by its number or a title's worth of words, and no list."""

        if not self.is_item(url):
            return False
        last = self._steps(url)[-1]
        return bool(
            _blog_address(urlsplit(url).path)
            or self._is_generic(last)
            or re.fullmatch(r"\d+", last)
            or len(re.findall(r"[^\W_]+", last)) >= 4
        )


def _blog_address(path: str) -> bool:
    return bool(re.search(r"^(?:/\w+)?/(?:19|20)\d\d/\d\d?/(?:\d\d?/)?[^/]+/?$", path))


def page_number(url: str) -> tuple[str, int | None]:
    """(the list an address belongs to, which page of it this is)."""

    parts = urlsplit(url)
    host = parts.netloc.lower().removeprefix("www.")
    match = _PAGE_NUMBER.search(parts.path)
    if match:
        return host + parts.path[: match.start()].rstrip("/"), int(match[1])
    query = parse_qsl(parts.query)
    number = [int(value) for key, value in query if key.lower() in {"page", "paged", "p", "pg"}
              and value.isascii() and value.isdigit()]
    rest = sorted((k, v) for k, v in query if k.lower() not in {"page", "paged", "p", "pg"})
    name = host + parts.path.rstrip("/") + (f"?{rest}" if rest else "")
    return name, number[0] if number else None


# The most of a list entry that is kept as its title.
MAX_TITLE = 300


# ── where a date may be found ──────────────────────────────────────────────
def address_date(url: str, today: date) -> date | None:
    """The date in an address: /2026/11/, or a time that a system named the file by."""

    path = urlsplit(url).path
    match = re.search(r"/((?:19|20)\d\d)/(\d\d?)/(?:(\d\d?)/)?", path)
    if match:
        year, month, day = int(match[1]), int(match[2]), match[3]
        if day and _date(year, month, int(day)):
            return _date(year, month, int(day))
        first = _date(year, month, 1)
        # Some day of that month, so its last.
        return first and (first + timedelta(days=31)).replace(day=1) - timedelta(days=1)

    name = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    seconds = None
    if re.fullmatch(r"\d{10}(?:\d{3})?", name):  # 1788451260.pdf
        seconds = int(name[:10])
    elif re.fullmatch(r"(?=.*[a-f])[0-9a-f]{13}", name):  # PHP's uniqid(), 68903043ae3c7.pdf
        seconds = int(name[:8], 16)
    if seconds is None:
        return None
    found = datetime.fromtimestamp(seconds, timezone.utc).date()
    return found if date(2005, 1, 1) <= found <= today + timedelta(days=1) else None


def _target(tag: Tag, base_url: str) -> str:
    href = tag.get("href")
    if not isinstance(href, str) or re.match(r"\s*(?:#|mailto:|tel:|javascript:|$)", href, re.I):
        return ""
    try:
        return urljoin(base_url, href.strip())
    except ValueError:
        return ""


def _dates_of(item: Tag) -> date | None:
    """When an entry of a list was posted, going by what stands in it."""

    posted = [parse_day(tag.get("datetime")) for tag in item.find_all("time")]
    for text in item.find_all(string=True):
        if type(text) is NavigableString and text.strip():
            in_link = text.find_parent("a") is not None
            posted.append(_posted(str(text), in_link))
    posted = [found for found in posted if found] or _in_pieces(item)
    if not posted:
        return None
    # The later of when it was posted and what it is about: an event is news until
    # it is over.
    return max([*posted, *dates_in(item.get_text(" "))])


def _in_pieces(item: Tag) -> list[date]:
    """A date set in a box of its own, the day above the month: <b>15</b><i>Mar 2026</i>."""

    boxes = [
        (len(text), text, box.find_parent("a") is not None)
        for box in item.find_all(True)
        if box.name != "a"
        and box.find("a") is None
        and len(text := box.get_text(" ", strip=True)) < 60
    ]
    for _size, text, in_link in sorted(boxes, key=lambda box: box[0]):
        if posted := _posted(text, in_link):
            return [posted]
    return []


def link_dates(soup: BeautifulSoup, base_url: str) -> dict[str, date]:
    """The date that a page shows beside each of its links."""

    return read_links(soup, base_url)[0]


def _shorten(text: str) -> str:
    return " ".join(text.split())[:MAX_TITLE]


def read_links(soup: BeautifulSoup, base_url: str) -> tuple[dict[str, date], dict[str, str]]:
    """What a page shows about each of its links: (its date, its title).

    The title is all the text of the list entry, since the link itself often just
    says "View".
    """

    links = [(tag, url) for tag in soup.find_all("a", href=True) if (url := _target(tag, base_url))]
    # How many different addresses each element holds, for the elements around links.
    held: dict[int, set[str]] = {}
    for tag, url in links:
        for parent in tag.parents:
            held.setdefault(id(parent), set()).add(url)

    found: dict[str, date] = {}
    titles: dict[str, str] = {}
    alone: dict[int, tuple[Tag, list[tuple[Tag, str]]]] = {}

    for tag, url in links:
        # The largest element that is about this one link.
        item = tag
        for parent in tag.parents:
            if parent.name in ("body", "html", "[document]") or len(held[id(parent)]) > 1:
                break
            item = parent
        title = _shorten(item.get_text(" "))
        if len(title) > len(titles.get(url, "")):
            titles[url] = title
        posted = _dates_of(item)
        if posted:
            found[url] = max(posted, found.get(url, posted))
        elif item.parent is not None:
            alone.setdefault(id(item.parent), (item.parent, []))[1].append((item, url))

    for parent, items in alone.values():
        if len(items) >= 3:
            for url, posted in _paired(parent, items).items():
                found.setdefault(url, posted)

    return found, titles


def _paired(parent: Tag, items: list[tuple[Tag, str]]) -> dict[str, date]:
    """Dates of a list that has no element around each entry: title, date, title, date."""

    address = {id(item): url for item, url in items}
    row: list[str | date] = []

    for child in parent.children:
        if id(child) in address:
            if not row or row[-1] != address[id(child)]:
                row.append(address[id(child)])
        elif isinstance(child, Tag) and child.find("a", href=True):
            return {}
        else:
            text = child.get_text(" ") if isinstance(child, Tag) else str(child)
            posted = _posted(text, in_link=False)
            if posted:
                row.append(posted)

    if len(row) % 2 or len(row) < 6:
        return {}
    pairs = list(zip(row[::2], row[1::2]))
    if all(isinstance(a, str) and isinstance(b, date) for a, b in pairs):
        return dict(pairs)
    if all(isinstance(a, date) and isinstance(b, str) for a, b in pairs):
        return {url: posted for posted, url in pairs}
    return {}


def page_date(soup: BeautifulSoup) -> date | None:
    """When a page says that it was published. Not when it was last touched."""

    for tag in soup.find_all("meta"):
        name = str(tag.get("property") or tag.get("name") or tag.get("itemprop") or "").lower()
        if name in {"article:published_time", "datepublished", "og:published_time", "publish_date"}:
            if found := parse_day(tag.get("content")):
                return found

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except ValueError:
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if isinstance(node, dict):
                graph = node.get("@graph")
                for entry in [node, *(graph if isinstance(graph, list) else [])]:
                    # A WebPage has one too, and may be a list made years ago.
                    if isinstance(entry, dict) and re.search(
                        "article|posting", str(entry.get("@type")), re.IGNORECASE
                    ):
                        if found := parse_day(entry.get("datePublished")):
                            return found

    # "Publish Date : December 5, 2026"
    text = ""
    for part in soup.find_all(string=True):
        if type(part) is not NavigableString or part.find_parent(["script", "style"]):
            continue
        text += " " + _plain(str(part)).strip()
    labelled = [
        _read(match)
        for match in _DATE.finditer(text)
        if _PUBLISHED.search(text[max(0, match.start() - 40): match.start()])
    ]
    # More than one, and they are those of a list.
    return labelled[0] if len(labelled) == 1 else None


# ── the limit ──────────────────────────────────────────────────────────────
@dataclass
class RecentPolicy:
    """How far back a crawl goes for notices, news and events."""

    # 0 takes them all.
    days: int = 31
    # More words that name such a section on this site, such as "jobs".
    sections: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if isinstance(self.days, bool) or not isinstance(self.days, int) or self.days < 0:
            raise ValueError("recent.days must be a whole number of days, or 0 for no limit")


class AgeLimit:
    """What a crawl knows about the age of the items it comes across."""

    def __init__(self, policy: RecentPolicy, today: date):
        self.today = today
        self.since = today - timedelta(days=policy.days) if policy.days else None
        self.sections = Sections(policy.sections)
        # Address -> the date the site gives it.
        self._posted: dict[str, date] = {}
        # Address -> a day it already existed on, so it is at least that old.
        self._existed: dict[str, date] = {}
        # List -> the page from which on everything in it is too old.
        self._ends: dict[str, int] = {}

    def saw(self, key: str, posted: date | None) -> None:
        if posted:
            self._posted[key] = max(posted, self._posted.get(key, posted))

    def existed(self, key: str, day: date | None) -> None:
        if day:
            self._existed[key] = min(day, self._existed.get(key, day))

    def published(self, key: str, url: str) -> date | None:
        """The best date there is for an item."""

        return self._posted.get(key) or address_date(url, self.today)

    def stated(self, key: str, url: str) -> str:
        """That date for a record, or "" if the item is only known to be old."""

        day = self.published(key, url)
        return day.isoformat() if day else ""

    def too_old(
        self, key: str, url: str, *, listed_on: str = "", is_file: bool = False
    ) -> date | None:
        """The date of an item that is past the limit, or None if it is to be taken.

        A file counts as an item if its address says so or a list of items links it.
        """

        if self.since is None:
            return None
        in_section = self.sections.covers(url) if is_file else self.sections.is_item(url)
        if not in_section and not (is_file and listed_on and self.sections.covers(listed_on)):
            return None
        day = self.published(key, url)
        # "Not changed since" is no proof for a list: new items do not change it.
        if day is None and (is_file or self.sections.is_surely_one(url)):
            day = self._existed.get(key)
        return day if day and day < self.since else None

    def read_list(self, url: str, shown: list[date]) -> None:
        """Note where a list, newest first, leaves the limit behind."""

        if self.since is None or len(shown) < 3 or not self.sections.covers(url):
            return
        if max(shown) < self.since and shown == sorted(shown, reverse=True):
            name, number = page_number(url)
            self._ends[name] = min(number or 1, self._ends.get(name, number or 1))

    def past_the_end(self, url: str) -> bool:
        """Is this a further page of a list that is already too old?"""

        name, number = page_number(url)
        return number is not None and name in self._ends and number > self._ends[name]
