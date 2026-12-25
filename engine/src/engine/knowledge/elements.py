"""One shape for parsed content, whichever reader produced it.

Docling and the OCR model both return elements in reading order. `render` turns
them into the markdown `CleanDocument.text` holds, and records where each page
starts so a citation can name the page.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from engine.knowledge.extraction import rows_to_markdown

# Bangla vowel signs, candrabindu/anusvara/visarga, nukta, hasanta, au length mark.
_MARK = "[\u0981-\u0983\u09bc\u09be-\u09c4\u09c7\u09c8\u09cb-\u09cd\u09d7\u09e2\u09e3]"
_GAP = "[ \t\u00a0]+"
# PDF text layers often split a vowel sign from its consonant. Set apart on both
# sides ("খ ু লবে") it joins both neighbours; only before it ("ক ি"), the one before.
_ISOLATED_MARK = re.compile(f"{_GAP}({_MARK}){_GAP}")
_DETACHED_MARK = re.compile(f"{_GAP}(?={_MARK})")

# Letters that Bijoy-era fonts draw as Bangla, and that real text rarely holds.
_LEGACY_CHARS = re.compile("[\u00a1-\u00ff\u0160\u0161\u0178\u0192\u02c6\u2020\u2021\u2030]")
_LEGACY_SHARE = 0.05


@dataclass
class Element:
    kind: str  # "heading", "text" or "table"
    text: str = ""
    rows: list[list[str]] = field(default_factory=list)
    page: int | None = None  # 1-based


def clean_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text).replace("\u25cc", "")
    text = _DETACHED_MARK.sub("", _ISOLATED_MARK.sub(r"\1", text))
    text = re.sub(_GAP, " ", text)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r" *\n *", "\n", text)).strip()


def is_legacy_bangla(text: str) -> bool:
    """Text typed in an old Bangla font: `cÖ‡KŠkj` where the page shows প্রকৌশল."""
    letters = re.sub(r"\s", "", text)
    return bool(letters) and len(_LEGACY_CHARS.findall(letters)) / len(letters) > _LEGACY_SHARE


def render(elements: list[Element]) -> tuple[str, list[list[int]]]:
    """Markdown, plus `[offset, page]` for each place the page changes."""
    parts: list[str] = []
    page_offsets: list[list[int]] = []
    length = 0
    for element in elements:
        if element.kind == "table":
            block = rows_to_markdown(element.rows)
        elif element.kind == "heading":
            block = "## " + element.text.replace("\n", " ")
        else:
            block = element.text
        if not block:
            continue
        if parts:
            length += 2  # the blank line between blocks
        if element.page and (not page_offsets or page_offsets[-1][1] != element.page):
            page_offsets.append([length, element.page])
        parts.append(block)
        length += len(block)
    return "\n\n".join(parts), page_offsets
