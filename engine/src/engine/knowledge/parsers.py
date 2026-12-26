"""
Format-agnostic document parsing.

pdf.py holds the PDF engines (pymupdf / pdfplumber) since there's real
fallback logic between two libraries there. docx has one library, one
function, no engine choice — so it lives directly in this file instead
of a separate docx.py.

parse_document() is the single entry point documents.py should call.
It never needs to know file extensions or handle per-format errors —
that's all resolved here.
"""

import zipfile
from collections.abc import Callable

from engine.knowledge.extraction import rows_to_markdown
from engine.knowledge.tables import docx_grid, flatten

from .office import converted
from .pdf import (
    extract_pymupdf,
    extract_pdfplumber,
    extract_pdfplumber_positioned,
    has_real_tables,
    is_garbled,
    extract_ocr,
    lacks_common_words,
    has_garbled_paragraph,  # added
    join_pages,
)

PDF_ENGINES = {
    "pymupdf": extract_pymupdf,
    "pdfplumber": extract_pdfplumber,
    "pdfplumber_positioned": extract_pdfplumber_positioned,
}


# is_garbled() and lacks_common_words() both deliberately punt (return
# False) on text shorter than their own thresholds — reasonable so they
# don't false-flag short legitimate documents, but it means anything
# under both thresholds slips past unchecked. That's exactly the gap a
# watermark-only text layer falls into (e.g. "CamScanner", 10 chars) —
# real text, non-garbled, but not real content. This floor catches it.
MIN_TRUSTED_CHARS = 30  # comfortably below the shortest real doc in the CUET corpus (334 chars)

def parse_doc(path: str) -> dict:
    with converted(path) as docx_path:
        return parse_docx(str(docx_path))

def parse_pdf(path: str, engine: str = "auto") -> dict:
    if engine == "auto":
        engine = "pdfplumber_positioned" if has_real_tables(path) else "pymupdf"
    pages, tables = PDF_ENGINES[engine](path)
    text, page_offsets = join_pages(pages)
    ocr_used = False
    # ...rest of the function is unchanged from here

    bad_empty = not text.strip()
    bad_short = len(text.strip()) < MIN_TRUSTED_CHARS
    bad_garbled = is_garbled(text)
    bad_common = lacks_common_words(text)

    if (
        bad_empty
        or bad_short
        or bad_garbled
        or bad_common
    ):
        print(
            "OCR TRIGGER:",
            path,
            {
                "empty": bad_empty,
                "short": bad_short,
                "garbled": bad_garbled,
                "common_words": bad_common,
                "chars": len(text.strip()),
            },
        )
        pages, tables = extract_ocr(path)
        text, page_offsets = join_pages(pages)
        ocr_used = True

    return {
        "text": text,
        "tables": tables,
        "empty": not text,
        "ocr_used": ocr_used,
        "page_offsets": page_offsets,
    }


def extract_docx(path: str) -> tuple[str, list]:
    # Imported here, not at module level, so importing parsers.py doesn't
    # hard-fail for anyone without python-docx installed — same convention
    # as fitz/pdfplumber inside the PDF engine functions.
    from docx import Document
    from docx.oxml.ns import qn

    doc = Document(path)
    # python-docx does not see what is inside a content control (a date picker, a
    # drop-down, a repeating row), and the cells after it would move over.
    for control in reversed(doc.element.body.xpath(".//w:sdt")):
        for content in control.findall(qn("w:sdtContent")):
            for child in list(content):
                control.addprevious(child)
        control.getparent().remove(control)
    text_parts, tables = [], []

    # doc.paragraphs and doc.tables lose interleaving order on their own
    # (all paragraphs, then all tables) — walking the XML body directly
    # preserves document order.
    for element in doc.element.body:
        if element.tag.endswith('}p'):
            para = next(p for p in doc.paragraphs if p._p == element)
            if para.text.strip():
                text_parts.append(para.text)
        elif element.tag.endswith('}tbl'):
            table = next(t for t in doc.tables if t._tbl == element)
            titles, rows = flatten(grid := docx_grid(table))
            if len(rows) < 2 or len(rows[0]) < 2:  # a letterhead or signature block
                cells = {id(cell): cell.text for row in grid for cell in row if cell.text}
                text_parts.extend(cells.values())
                continue
            tables.append(rows)
            text_parts.extend([*titles, rows_to_markdown(rows)])

    return "\n".join(text_parts), tables


def parse_docx(path: str) -> dict:
    text, tables = extract_docx(path)
    return {"text": text.strip(), "tables": tables, "empty": len(text.strip()) == 0}


def sniff_type(path: str) -> str | None:
    """Identify file type from content, for files with missing/untrustworthy
    extensions (common when crawling — e.g. download.php?id=123)."""
    with open(path, "rb") as f:
        header = f.read(4)

    if header == b"%PDF":
        return "pdf"

    if header == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(path) as z:
                if "word/document.xml" in z.namelist():
                    return "docx"
        except zipfile.BadZipFile:
            pass

    return None


def parse_document(path: str) -> dict:
    """Single entry point — dispatches by extension, falling back to
    content-sniffing when the extension is missing or untrustworthy."""
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else None
    file_type = ext if ext in ("pdf", "docx", "doc") else sniff_type(path)

    if file_type == "pdf":
        return parse_pdf(path)
    if file_type == "docx":
        return parse_docx(path)
    if file_type == "doc":
        return parse_doc(path)
    raise ValueError(f"Unsupported or unrecognized file type: {path}")


def build_parser(name: str) -> Callable[[str], dict]:
    """Map `parser:` in an extract config to a parser. Settings are checked
    here, so a missing key stops the run instead of failing every file."""
    if not name:
        return parse_document
    if name in ("docling", "docling-rapidocr"):
        from .docling import DoclingParser

        return DoclingParser.from_env(rapidocr=name == "docling-rapidocr")
    raise ValueError(
        f"Unknown parser: {name!r}. Supported: '' (built in), 'docling', 'docling-rapidocr'."
    )


def ingest_batch(paths: list[str]) -> tuple[list[dict], list[dict]]:
    """Batch entry point for crawled files. A single malformed/unexpected
    file (dead-link HTML page, broken PDF, stray image with no extension)
    is expected at crawl scale — it's logged and skipped, not a hard
    failure that kills the rest of the batch."""
    results, skipped = [], []
    for path in paths:
        try:
            results.append(parse_document(path))
        except ValueError as e:
            skipped.append({"path": path, "reason": str(e)})
    return results, skipped