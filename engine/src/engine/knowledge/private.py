"""Text that must never reach an index: nobody should be able to ask for it.

Clearance notices (NOC) for passports are published on university sites as
scanned letters. They print the national ID numbers and birth dates of staff,
their spouses and their children. When in doubt, a file is withheld.

`live/withheld.json` remembers every one found. To release a file withheld by
mistake, move its line there from "withheld" to "released". `include_private: true`
in configs/index.<site>.yaml switches all of this off for one site.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlsplit

# Raise this when the rules change, so files already judged are judged again.
RULES = 1

# Between letters only: "NOC_Rahim.pdf" and "NOC2024" name one, "knock" does not.
_START, _END = r"(?<![^\W\d_])", r"(?![^\W\d_])"


def _pattern(regex: str) -> re.Pattern:
    # Stored the way _words() stores the text it is matched with.
    return re.compile(unicodedata.normalize("NFC", regex), re.I)


_OBJECTION = _pattern(rf"{_START}no[\W_]+objection|অনাপত্তি")
_NOC = _pattern(rf"{_START}N\.?O\.?C\.?s?{_END}|{_OBJECTION.pattern}|এন[\s.]*ও[\s.]*সি")
# Loose, because scans are misread: "pass-\nport", "pass port", "passpon". The
# second Bangla spelling is how some fonts store the same word.
_PASSPORT = _pattern(rf"{_START}pass[\W_]*p[o0]\w+|পাসপোর্ট|পাসপাের্ট")
# What such a letter says about a person, whatever it calls itself.
_ID = rf"{_START}N\.?I\.?D{_END}|national\s+id|জাতীয়\s+পরিচয়"
_BORN = r"date\s+of\s+birth|জন্ম\s*তারিখ"
_PERSONAL = _pattern(rf"{_ID}|{_BORN}|(?:visit|travel)\s+abroad")
# The same with somebody's number or date filled in, unlike a form or a circular.
_FILLED_IN = _pattern(rf"(?:{_ID})\D{{0,40}}\d(?:[\s-]?\d){{9,16}}|(?:{_BORN})\W{{0,10}}\d")
# What a job circular asks for, which says nothing about anybody.
_PHOTO = _pattern(
    rf"{_START}passport[\W_]*(?:sized?|photo\w*)|(?:পাসপোর্ট|পাসপাের্ট)[\W_]*(?:সাইজ|আকার)"
)
# The other NOC: a network operations centre.
_NETWORK = _pattern(r"\bnetwork|\bbandwidth\b|\bhelp\s?desk\b")
_COMMON = frozenset(
    "the of and to in for is on by with be are at as "
    "ও এবং এই এর জন্য করা হতে থেকে না হবে কোন যে অথবা সকল".split()
)


def _words(text: str) -> str:
    # Bangla vowels can be stored whole or in two parts.
    return _PHOTO.sub(" ", unicodedata.normalize("NFC", text).replace("\u00ad", ""))


def url_words(url: str) -> str:
    """The words in an address: /uploads/NOC_Rahim.pdf says what the file is."""
    parts = urlsplit(url)
    return re.sub(r"[/_\-+.&=]+", " ", unquote(f"{parts.path} {parts.query}"))


def names_noc(label: str) -> bool:
    return bool(_NOC.search(_words(label)))


def is_noc_listing(url: str) -> bool:
    """True for a page that lists NOCs, or is about one: /notices/noc, ?category=noc.

    Many of the files linked from one are scans with no readable text, so nothing
    in the file itself would say what it is.
    """
    parts = urlsplit(url)
    values = [*unquote(parts.path).split("/"), *(value for _, value in parse_qsl(parts.query))]
    return any(names_noc(url_words(value)) for value in values)


def is_below_noc_listing(url: str) -> bool:
    """True for /notices/noc/9, but not for the listing /notices/noc itself."""
    above, _, last = unquote(urlsplit(url).path).rstrip("/").rpartition("/")
    return bool(last) and is_noc_listing(f"https://x{above}")


def _readable(text: str) -> bool:
    """True for text that is plainly English or Bangla prose, not a badly read scan."""
    words = text.lower().split()
    return len(words) >= 40 and sum(word in _COMMON for word in words) / len(words) >= 0.08


def has_details(text: str) -> bool:
    """True for an NOC of any kind that gives somebody's ID number or birth date."""
    text = _words(text)
    return bool(_NOC.search(text) and _FILLED_IN.search(text))


def is_private(text: str, label: str = "", listed: bool = False, scan: bool = True) -> bool:
    """True for a passport NOC, or a text that may be one.

    `label` is what the site calls it: the words of the links to it and its file
    name. `listed` is for a file or page found under a list of NOCs, or linked
    from a page that is about one. A menu links to ordinary files from
    there too, so a text that can be read still speaks for itself. `scan` is
    False for a web page, whose text cannot have been misread.
    """
    text, label = _words(text), _words(label)
    both = f"{label}\n{text}"
    called_noc = listed or bool(_NOC.search(label))

    if not called_noc and not _NOC.search(text):
        return False
    if _PASSPORT.search(both) or has_details(text):
        return True
    if called_noc and (_OBJECTION.search(both) or _PERSONAL.search(text)):
        return True
    if _NETWORK.search(both):
        return False
    if called_noc and _NOC.search(text):
        return True
    return scan and not _readable(text)
