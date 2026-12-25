"""Reads scanned pages with a self-hosted OCR model.

Talks to the OCR gateway in the Synapse repo (`deploy/ocr-gateway`): upload a
document, wait, fetch its elements. The gateway turns pages upright and runs the
model (Surya 2.5 today), so changing the model changes nothing here. Pages never
go to an outside service.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from engine.knowledge.elements import Element, clean_text

POLL_SECONDS = 2.0
MAX_PAGES_PER_REQUEST = 50  # the gateway's own limit
_FAILED = {"failed", "deleted"}


class OcrError(RuntimeError):
    """The gateway could not read a document."""


@dataclass
class OcrResult:
    elements: list[Element] = field(default_factory=list)
    # 1-based page -> why it could not be read.
    failed_pages: dict[int, str] = field(default_factory=dict)


def _table_rows(html: str) -> list[list[str]]:
    """A cell spanning columns fills the rest with blanks, so columns line up."""
    rows = []
    for tr in BeautifulSoup(html, "html.parser").find_all("tr"):
        cells: list[str] = []
        for cell in tr.find_all(["td", "th"]):
            span = str(cell.get("colspan", "1"))
            cells.append(clean_text(cell.get_text(" ", strip=True)))
            cells.extend([""] * (int(span) - 1 if span.isdigit() else 0))
        if any(cells):
            rows.append(cells)
    return rows


def to_elements(raw: list[dict]) -> list[Element]:
    """The gateway's Unstructured-shaped elements, in reading order."""
    elements = []
    for item in raw:
        meta = item.get("metadata") or {}
        page = meta.get("page_number")
        if item.get("type") == "Table" and meta.get("text_as_html"):
            rows = _table_rows(meta["text_as_html"])
            if rows:
                elements.append(Element("table", rows=rows, page=page))
            continue
        text = clean_text(item.get("text") or "")
        # On page one the header is the letterhead: office, memo number, date.
        # Later pages only repeat it.
        skipped = item.get("type") == "Footer" or (item.get("type") == "Header" and page != 1)
        if text and not skipped:
            kind = "heading" if item.get("type") == "Title" else "text"
            elements.append(Element(kind, text=text, page=page))
    return elements


class OcrClient:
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
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=60.0,
            transport=transport or httpx.HTTPTransport(retries=2),
        )

    def read_pages(self, path: str | Path, pages: list[int]) -> OcrResult:
        """Read these 1-based pages of a PDF. Page numbers stay the file's own."""
        result = OcrResult()
        for start in range(0, len(pages), MAX_PAGES_PER_REQUEST):
            self._read(Path(path), pages[start : start + MAX_PAGES_PER_REQUEST], result)
        return result

    def _read(self, path: Path, pages: list[int], result: OcrResult) -> None:
        deadline = time.monotonic() + self.timeout
        url = f"/v1/documents/{self._submit(path, pages, deadline)}"
        while True:
            status = self._http.get(url).raise_for_status().json()
            if status["state"] == "done":
                break
            if status["state"] in _FAILED:
                raise OcrError(f"{path.name}: {status.get('error') or status['state']}")
            if time.monotonic() > deadline:
                raise OcrError(f"{path.name}: OCR timed out after {self.timeout:.0f} s")
            time.sleep(self.poll_seconds)

        payload = self._http.get(f"{url}/result").raise_for_status().json()
        self._http.delete(url)  # results expire by themselves; this frees the space sooner
        result.elements.extend(to_elements(payload["elements"]))
        for row in payload.get("page_details", []):
            if row.get("error"):
                result.failed_pages[row["number"]] = row["error"]

    def _submit(self, path: Path, pages: list[int], deadline: float) -> str:
        while True:
            with path.open("rb") as handle:
                reply = self._http.post(
                    "/v1/documents",
                    files={"file": (path.name, handle, "application/pdf")},
                    data={"pages": ",".join(map(str, pages))},
                )
            if reply.status_code != 429:
                return reply.raise_for_status().json()["id"]
            wait = float(reply.headers.get("Retry-After", 10))
            if time.monotonic() + wait > deadline:
                raise OcrError(f"{path.name}: the OCR queue stayed full")
            time.sleep(wait)
