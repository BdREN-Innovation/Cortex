"""Pictures of the PDF pages an answer rests on, so that a reader can see the source.

Most useful for scans, tables and forms, where the text alone says little. Drawn
from the copy the crawler saved, so nothing is downloaded. Only a live index knows
where that copy is.

TEAM B OWNS THIS FILE.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from pathlib import Path

from engine.contracts.answers import Answer, Citation
from engine.contracts.documents import CleanDocument, make_doc_id
from engine.contracts.jsonio import read_jsonl
from engine.knowledge.store import resolve_index

log = logging.getLogger(__name__)

MAX_PAGES = 3  # of one source
LONGEST_SIDE = 1600  # pixels: small print can be read, and a page takes about 200 KB


def add_pictures(answer: Answer, index: str | Path, data_root: str | Path) -> None:
    """Save a picture of each cited PDF page, and note its path in the citation.

    A source that cannot be drawn is left out: the answer is as good without it.
    """
    named = {int(number) for number in re.findall(r"\[(\d+)\]", answer.text)}
    cited = [c for n, c in enumerate(answer.citations, start=1) if n in named]
    wanted = [c for c in cited or answer.citations if c.page_start]
    if not wanted:
        return

    ids = {citation.doc_id for citation in wanted}
    try:
        path = resolve_index(index) / "documents.jsonl"
        rows = read_jsonl(path, factory=CleanDocument.from_dict)
        docs = {doc.doc_id: doc for doc in rows if doc.doc_id in ids}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("No pictures, which need a live index: %s", exc)
        return
    for citation in wanted:
        if doc := docs.get(citation.doc_id):
            try:
                citation.pictures = _draw(citation, doc, Path(data_root))
            except Exception as exc:
                log.warning("No picture of %s: %s", citation.canonical_url, exc)


def forget_pictures(data_root: str | Path, site: str, urls: Iterable[str]) -> None:
    """Delete the pictures of files now known to be private."""
    ids = {make_doc_id(url) for url in urls}
    for path in (Path(data_root) / "pictures" / site).glob("*-v*-p*"):
        if path.name.split("-v")[0] in ids:
            path.unlink(missing_ok=True)


def _draw(citation: Citation, doc: CleanDocument, data_root: Path) -> list[str]:
    import fitz

    folder = data_root / "pictures" / doc.university_id
    last = min(max(citation.page_end, citation.page_start), citation.page_start + MAX_PAGES - 1)
    # The version, because the file at this address may be replaced.
    paths = {
        page: folder / f"{doc.doc_id}-v{doc.meta.get('version', 1)}-p{page}.jpg"
        for page in range(citation.page_start, last + 1)
    }
    if not all(path.is_file() for path in paths.values()):
        folder.mkdir(parents=True, exist_ok=True)
        # `html_path` is where a crawl saved the document, whatever its type.
        with fitz.open(data_root / "sites" / doc.university_id / doc.html_path) as pdf:
            for number, path in paths.items():
                page = pdf[number - 1]
                scale = LONGEST_SIDE / max(page.rect.width, page.rect.height)
                picture = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                new = path.with_suffix(f".{os.getpid()}.new")
                new.write_bytes(picture.tobytes("jpeg", jpg_quality=80))
                os.replace(new, path)
    return [str(path) for path in paths.values()]
