"""Digital documents through docling-serve, scanned pages through OCR.

Docling keeps headings, tables and page numbers. A page without usable text is a
scan, and goes to up to two readers in turn:

    RapidOCR, inside Docling    `parser: docling-rapidocr`. English only: on
                                Bangla it returns gibberish instead of failing,
                                so a page is kept only if it reads as English.
    the OCR gateway             if OCR_URL is set. Takes whatever is left.

A page neither could read is reported with the reason, never indexed.

Set in engine/.env:
    DOCLING_URL, DOCLING_API_KEY    required
    OCR_URL, OCR_API_KEY            optional
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

from engine.knowledge.elements import Element, clean_text, is_legacy_bangla, render
from engine.knowledge.ocr import OcrClient, OcrError
from engine.knowledge.office import LEGACY_OFFICE, converted
from engine.knowledge.pdf import (
    _COMMON_ENGLISH_WORDS,
    _WORD_RE,
    is_garbled,
    lacks_common_words,
)
from engine.knowledge.tables import docling_grid, flatten

load_dotenv()

log = logging.getLogger(__name__)

POLL_SECONDS = 2.0  # docling-serve ignores `wait`; without a gap the loop spins
PAGES_PER_TASK = 50  # smaller tasks use less memory and stay inside the time limit
MIN_CHARS_PER_PAGE = 50  # below this a page is a scan, or a scanner's watermark
PICTURE_SHARE = 0.8  # a picture covering this much of a page is a scan of it
MIN_COMMON_SHARE = 0.1  # of a scanner's English words; prose has far more
# Share of a page's characters that sit in Latin words of three letters or more.
# Measured on 44 random CUET scans: English 0.65 and up, Bangla 0.44 and below.
MIN_ENGLISH_SHARE = 0.55
_LATIN_WORD = re.compile(r"[A-Za-z]{3,}")
_CJK = re.compile("[\u3000-\u9fff\uff00-\uffef]")  # how RapidOCR misreads Bangla
_PENDING = {"pending", "started"}
# Why a page is unread.
NEEDS_BANGLA_OCR = "needs_bangla_ocr"  # it has writing, and that is not English
NO_TEXT = "no_text"  # blank, a photograph, or too faint
OCR_FAILED = "ocr_failed"
NOT_TRIED = "no_ocr"
_BENGALI = re.compile("[\u0980-\u09ff]")
_SUFFIXES = {".pdf", ".docx", ".xlsx", ".pptx"}


class DoclingError(RuntimeError):
    """Docling could not convert a file."""


# ── Docling's document -> elements ─────────────────────────────────────────


def _page(node: dict) -> int | None:
    prov = node.get("prov") or []
    return prov[0].get("page_no") if prov else None


def _table_elements(table: dict, sheet: str = "") -> list[Element]:
    grid = docling_grid(table["data"], clean_text)
    titles, rows = flatten(grid)
    page = _page(table)
    # Letterheads and signature blocks are laid out as one-row or one-column tables.
    if len(rows) < 2 or len(rows[0]) < 2:
        cells = {id(cell): cell.text for row in grid for cell in row if cell.text}
        if sheet and len(rows) == 1:  # "Total | 2500" at the foot of a list
            return [Element("text", text=" | ".join(cells.values()), page=page)]
        return [Element("text", text=text, page=page) for text in cells.values()]
    above = [Element("text", text=title, page=page) for title in titles]
    return [*above, Element("table", rows=rows, page=page)]


# More above a list than this is a list or a note of its own, not a title.
_MAX_TITLES, _MAX_TITLE_CHARS = 2, 120
_NOTE = re.compile(r"\s*(?:\*|note\b|n\.?\s?b\b|source\b|বি\s?\.?\s?দ্র|বিঃ\s?দ্রঃ)", re.IGNORECASE)


def _is_title(text: str) -> bool:
    has_words = re.search(r"[^\W\d_]", text)
    return bool(has_words) and " | " not in text and not _NOTE.match(text)


def _columns(table: dict) -> tuple[float, float] | None:
    """The columns of its sheet that a table of a workbook covers."""
    prov = table.get("prov") or [{}]
    box = prov[0].get("bbox")
    return (box["l"], box["r"]) if box else None


def _under_its_title(
    sheet: str,
    before: list[Element],
    found: list[Element],
    where: dict[int, tuple[float, float] | None],
) -> list[Element]:
    """A table of a workbook, under a heading that names the sheet and the list.

    A heading is repeated on every chunk, so each row says which list it is in.
    Takes the title off the end of `before` if it stands there. `where` gives the
    columns of each table and text.
    """
    *own, table = found

    def is_above(text: Element) -> bool:
        ours, theirs = where.get(id(table)), where.get(id(text))
        return not (ours and theirs) or (theirs[0] < ours[1] and ours[0] < theirs[1])

    start = len(before)
    while start and before[start - 1].kind == "text":
        start -= 1
    loose = before[start:]
    # Text after another table may be about that one.
    if start and before[start - 1].kind == "table":
        loose = loose[-1:]
    if len(loose) > _MAX_TITLES or not all(_is_title(element.text) for element in loose):
        loose = []
    loose = [element for element in loose if is_above(element)]

    name = " – ".join([sheet, *(element.text for element in [*loose, *own])]).replace("\n", " ")
    if len(name) > _MAX_TITLE_CHARS:
        loose, name = [], sheet
    else:
        own = []
    taken = {id(element) for element in loose}
    before[:] = [element for element in before if id(element) not in taken]

    last = next((element for element in reversed(before) if element.kind == "heading"), None)
    if last and last.text == name:
        return [*own, table]
    if before and before[-1] == Element("heading", text=sheet):
        before.pop()  # the new heading starts with it
    return [Element("heading", text=name, page=table.page), *own, table]


def to_elements(doc: dict) -> list[Element]:
    nodes = {
        node["self_ref"]: node
        for group in ("groups", "texts", "tables", "pictures")
        for node in doc.get(group, [])
    }
    elements: list[Element] = []
    where: dict[int, tuple[float, float] | None] = {}

    def visit(node: dict, sheet: str = "") -> None:
        # "invisible" is a hidden sheet of a workbook.
        if node.get("content_layer") in ("furniture", "invisible"):
            return
        ref, label = node.get("self_ref", ""), node.get("label", "")
        if ref.startswith("#/tables/"):
            found = _table_elements(node, sheet)
            where.update((id(element), _columns(node)) for element in found)
            if sheet and found and found[-1].kind == "table":
                found = _under_its_title(sheet, elements, found, where)
            elements.extend(found)
            return
        if ref.startswith("#/texts/") and label not in ("page_header", "page_footer"):
            text = clean_text(node.get("text") or "")
            if text:
                kind = "heading" if label in ("title", "section_header") else "text"
                if label == "list_item":
                    text = "- " + re.sub(r"^[•●▪◦‣∙·\-–*]\s*", "", text)
                elements.append(Element(kind, text=text, page=_page(node)))
        if label == "sheet" and node.get("name"):
            sheet = clean_text(node["name"])
            elements.append(Element("heading", text=sheet))
        for child in node.get("children") or []:
            if child["$ref"] in nodes:
                visit(nodes[child["$ref"]], sheet)

    visit(doc["body"])
    return elements


class DoclingClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 1800.0,
        poll_seconds: float = POLL_SECONDS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.timeout = timeout
        self.poll_seconds = poll_seconds
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"X-Api-Key": api_key},
            timeout=60.0,
            transport=transport or httpx.HTTPTransport(retries=2),
        )

    def convert(
        self,
        path: str | Path,
        page_range: tuple[int, int] | None = None,
        *,
        read_scans: bool = False,
    ) -> list[Element]:
        """`read_scans` reads the picture of each page and ignores its text layer."""
        path = Path(path)
        form: dict = {
            "do_ocr": "false",
            "table_mode": "accurate",
            "to_formats": "json",
            "include_images": "false",
            "image_export_mode": "placeholder",
        }
        if read_scans:
            form |= {
                "do_ocr": "true",
                "force_ocr": "true",
                "ocr_preset": "rapidocr",
                "ocr_lang": ["en"],
            }
        if page_range:
            form["page_range"] = [str(page) for page in page_range]
        with path.open("rb") as handle:
            reply = self._http.post(
                "/v1/convert/file/async", files={"files": (path.name, handle)}, data=form
            )
        task = reply.raise_for_status().json()["task_id"]

        deadline = time.monotonic() + self.timeout
        while True:
            poll = self._http.get(f"/v1/status/poll/{task}").raise_for_status().json()
            status = poll["task_status"]
            if status not in _PENDING:
                break
            if time.monotonic() > deadline:
                raise DoclingError(f"{path.name}: timed out after {self.timeout:.0f} s")
            time.sleep(self.poll_seconds)

        payload = self._http.get(f"/v1/result/{task}").raise_for_status().json()
        document = (payload.get("document") or {}).get("json_content")
        if status != "success" or not document:
            reasons = "; ".join(e.get("error_message", "") for e in payload.get("errors") or [])
            raise DoclingError(f"{path.name}: {reasons or status}")
        return to_elements(document)


# ── Checking what RapidOCR read ────────────────────────────────────────────


def _element_text(element: Element) -> str:
    return element.text or " ".join(cell for row in element.rows for cell in row)


def _english_share(text: str) -> float:
    letters = re.sub(r"\s", "", text)
    return sum(map(len, _LATIN_WORD.findall(text))) / len(letters) if letters else 0.0


def _is_scrambled(text: str) -> bool:
    """A line read as loose letters (`These e  r ser   r e s e`), or a Bangla one."""
    if _CJK.search(text) and _english_share(text) < MIN_ENGLISH_SHARE:
        return True
    words = text.split()
    return len(words) >= 8 and sum(len(w) == 1 for w in words) > len(words) / 3


def check_english(elements: list[Element]) -> tuple[list[Element], str]:
    """What is usable of one page, and why the page is unread if nothing is."""
    text = " ".join(map(_element_text, elements))
    if len(re.sub(r"\s", "", text)) < MIN_CHARS_PER_PAGE:
        return [], NO_TEXT
    if _english_share(text) < MIN_ENGLISH_SHARE:
        return [], NEEDS_BANGLA_OCR
    return [e for e in elements if e.kind == "table" or not _is_scrambled(e.text)], ""


def _runs(pages: list[int]) -> list[tuple[int, int]]:
    """[1, 2, 3, 7] -> (1, 3), (7, 7): Docling takes a range, not a list."""
    runs: list[tuple[int, int]] = []
    for page in pages:
        if runs and page == runs[-1][1] + 1 and page - runs[-1][0] < PAGES_PER_TASK:
            runs[-1] = (runs[-1][0], page)
        else:
            runs.append((page, page))
    return runs


# ── Choosing a reader for each page ────────────────────────────────────────


def needs_ocr(text: str, is_picture: bool = False) -> bool:
    """A page whose text layer is missing or is not what the page shows.

    A scanner often leaves its own reading behind the picture of the page. Most
    read English only and turn Bangla into random Latin letters, a few of which
    spell "to" or "is" by chance, so a picture page needs a real share of them.
    """
    letters = re.sub(r"\s", "", text)
    if len(letters) < MIN_CHARS_PER_PAGE or is_garbled(text) or is_legacy_bangla(text):
        return True
    if is_picture:
        words = [word.lower() for word in _WORD_RE.findall(text)]
        return sum(w in _COMMON_ENGLISH_WORDS for w in words) < MIN_COMMON_SHARE * len(words)
    # A Bangla page may well hold twenty English words and none of the common ones.
    mostly_bangla = len(_BENGALI.findall(letters)) > len(letters) / 2
    return not mostly_bangla and lacks_common_words(text)


def _pages(path: Path) -> list[tuple[str, bool]]:
    """Each page's text layer, and whether the page is one big picture."""
    import fitz

    pages = []
    with fitz.open(path) as pdf:
        for page in pdf:
            area = PICTURE_SHARE * abs(page.rect)
            pictures = (fitz.Rect(image["bbox"]) & page.rect for image in page.get_image_info())
            pages.append((page.get_text(), any(abs(shown) >= area for shown in pictures)))
    return pages


class DoclingParser:
    """Callable as `parser(path)`, returning what `parsers.parse_document` does."""

    def __init__(
        self, docling: DoclingClient, ocr: OcrClient | None = None, *, rapidocr: bool = False
    ) -> None:
        self.docling = docling
        self.ocr = ocr
        self.rapidocr = rapidocr

    @classmethod
    def from_env(cls, *, rapidocr: bool = False) -> "DoclingParser":
        url, key = os.environ.get("DOCLING_URL"), os.environ.get("DOCLING_API_KEY")
        if not url or not key:
            raise ValueError("`parser: docling` needs DOCLING_URL and DOCLING_API_KEY")
        ocr_url, ocr_key = os.environ.get("OCR_URL"), os.environ.get("OCR_API_KEY")
        if bool(ocr_url) != bool(ocr_key):
            raise ValueError("Set both OCR_URL and OCR_API_KEY, or neither")
        if not ocr_url:
            which = "scans not in English" if rapidocr else "scanned pages"
            log.warning("OCR_URL is not set: %s will be reported, not read", which)
        ocr = OcrClient(ocr_url, ocr_key) if ocr_url else None
        return cls(DoclingClient(url, key), ocr, rapidocr=rapidocr)

    def __call__(self, path: str | Path) -> dict:
        path = Path(path)
        suffix = path.suffix.lower()
        if suffix in LEGACY_OFFICE:
            with converted(path) as modern:
                return self._parse_office(modern)
        if suffix == ".pdf":
            return self._parse_pdf(path)
        if suffix in _SUFFIXES:
            return self._parse_office(path)
        raise ValueError(f"Docling is not set up for this file type: {path}")

    def _parse_office(self, path: Path) -> dict:
        elements = self.docling.convert(path)
        if is_legacy_bangla(" ".join(e.text or str(e.rows) for e in elements)):
            # Unreadable to a search, and there is no page image to OCR.
            log.warning("%s is typed in an old Bangla font; its text is not used", path.name)
            return _result([], unread_reason="legacy_font")
        return _result(elements)

    def _parse_pdf(self, path: Path) -> dict:
        texts = _pages(path)
        has_ocr = self.rapidocr or self.ocr is not None
        # With an OCR model, every picture page gets a proper reading. Without
        # one, a scanner's own text is better than nothing where it is legible.
        scans = [
            n
            for n, (text, is_picture) in enumerate(texts, start=1)
            if (is_picture and has_ocr) or needs_ocr(text, is_picture)
        ]
        elements: list[Element] = []
        if len(scans) < len(texts):
            for first in range(1, len(texts) + 1, PAGES_PER_TASK):
                last = min(first + PAGES_PER_TASK - 1, len(texts))
                if all(n in scans for n in range(first, last + 1)):
                    continue
                whole = first == 1 and last == len(texts)
                elements += self.docling.convert(path, None if whole else (first, last))
            elements = [e for e in elements if e.page not in scans]

        unread = dict.fromkeys(scans, NOT_TRIED)
        if scans and self.rapidocr:
            read, unread = self._read_english(path, scans)
            elements += read
        if unread and self.ocr:
            try:
                read = self.ocr.read_pages(path, sorted(unread))
            except (OcrError, httpx.HTTPError) as error:
                # Keep the digital pages: losing them too would help nobody.
                log.error("OCR failed for %s: %s", path.name, error)
                unread = dict.fromkeys(unread, OCR_FAILED)
            else:
                elements += read.elements
                unread = dict.fromkeys(read.failed_pages, OCR_FAILED)
        if unread:
            log.warning("%s: %d of %d page(s) not read", path.name, len(unread), len(texts))
        # Stable, so reading order inside a page survives.
        elements.sort(key=lambda e: e.page or 0)
        by_reason: dict[str, list[int]] = {}
        for page in sorted(unread):
            by_reason.setdefault(unread[page], []).append(page)
        return _result(
            elements,
            unread_pages=sorted(unread),
            unread_by_reason=by_reason,
            ocr_used=len(unread) < len(scans),
            ocr_pages=[page for page in scans if page not in unread],
        )

    def _read_english(self, path: Path, pages: list[int]) -> tuple[list[Element], dict[int, str]]:
        """RapidOCR's reading of the English pages, and why each other page has none."""
        kept: list[Element] = []
        unread: dict[int, str] = {}
        for first, last in _runs(pages):
            try:
                read = self.docling.convert(path, (first, last), read_scans=True)
            except (DoclingError, httpx.HTTPError) as error:
                log.error("RapidOCR failed for %s: %s", path.name, error)
                unread |= dict.fromkeys(range(first, last + 1), OCR_FAILED)
                continue
            for page in range(first, last + 1):
                usable, reason = check_english([e for e in read if e.page == page])
                kept += usable
                if reason:
                    unread[page] = reason
        return kept, unread


def _result(elements: list[Element], **extra) -> dict:
    text, page_offsets = render(elements)
    return {
        "text": text,
        "tables": [e.rows for e in elements if e.kind == "table"],
        "empty": not text,
        "ocr_used": False,
        "page_offsets": page_offsets,
        **extra,
    }
