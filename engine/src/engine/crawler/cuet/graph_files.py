"""Put CUET's downloaded files in its graph: what each is, its date, its department.

    file -- title, format, type, date
    file ISSUED_BY (department|institute|office)    the list's "Department" column
    file ABOUT (department|institute)               a department its title names

No model is involved. The site lists nearly every file in a table, and that row
is the evidence for the title, the date and the issuer. The two links differ on
purpose: an institute's office posts exam notices for other departments.

`type` comes from rules over the site's category and the title. A file no rule
fits gets no type, and is reported, rather than getting a guess.
"""

from __future__ import annotations

import re
from collections import defaultdict

from engine.contracts.documents import CleanDocument
from engine.knowledge.file_labels import Units, type_of_title
from engine.knowledge.graph import Graph, Source

# The site's own category, where it settles what a file is.
_BY_CATEGORY = {
    "Academic Calender": "calendar",
    "Appointments": "job",
    "Offices Orders/NOC": "order",
    "Tender/E-Tender": "tender",
}
# Used only when the title says nothing: the site misfiles a few under this one.
_CATEGORY_FALLBACK = {"Scholarship & Financial Aids": "scholarship"}


def _squash(text: str) -> str:
    return " ".join(text.split())


def type_of(title: str, category: str = "") -> tuple[str, bool]:
    """What a file is, in one word of TYPES, and whether its title says so rather
    than the category it is listed under. The type is empty when no rule fits."""
    if category in _BY_CATEGORY:
        return _BY_CATEGORY[category], False
    found = type_of_title(title)
    return (found, True) if found else (_CATEGORY_FALLBACK.get(category, ""), False)


def _rows(documents: list[CleanDocument]) -> dict[tuple[str, str], list[tuple]]:
    """(page, title) -> [(date, department, the row, the page)] from every list."""
    rows = defaultdict(list)
    for doc in documents:
        header: list[str] = []
        for line in doc.text.splitlines():
            if not line.startswith("|"):
                header = []
                continue
            cells = [_squash(cell) for cell in line.strip().strip("|").split("|")]
            if not header:
                header = cells
                continue
            at = next((i for i, name in enumerate(header) if name in ("Notice", "Title")), None)
            extra = len(cells) - len(header)
            if at is None or extra < 0 or not cells[at].strip("-"):
                continue
            # The table does not escape a "|" inside a title, so put it back together.
            title = _squash(" | ".join(cells[at : at + extra + 1]))
            row = dict(zip(header, [*cells[:at], title, *cells[at + extra + 1 :]], strict=True))
            found = (row.get("Date", ""), row.get("Department", ""), line, doc)
            rows[doc.canonical_url, title].append(found)
    return rows


def _heading(doc: CleanDocument) -> str:
    return next(line for line in doc.text.splitlines() if line.strip())


def _office_id(name: str) -> str:
    return "office:" + "-".join(re.findall(r"[\w\u0980-\u09ff]+", name.lower()))


def add_files(graph: Graph, documents: list[CleanDocument]) -> dict[str, list[str]]:
    """Add every downloaded file. Returns what could not be settled."""
    gaps: dict[str, list[str]] = {
        "files_without_list_entry": [],
        "files_without_type": [],
        "files_without_date": [],
        "files_without_department": [],
    }
    rows = _rows([doc for doc in documents if doc.file_type == "html"])
    units = Units(
        (id, name, graph.attributes.get((id, "code"), ("",))[0])
        for id, (kind, name, _) in graph.entities.items()
        if kind in ("department", "institute")
    )
    for doc in sorted(documents, key=lambda d: d.canonical_url):
        if doc.file_type == "html":
            continue
        file, title, meta = f"file:{doc.doc_id}", _squash(doc.title), doc.meta
        # The file itself: a reader is sent there, and its first words prove it was read.
        lines = [line.strip() for line in doc.text.splitlines() if line.strip()]
        opening = next((line for line in lines if re.search(r"\w{3}", line)), lines[0])
        itself = Source(doc.canonical_url, opening, doc.fetched_at)
        graph.add_entity(file, title, itself)
        graph.add_attribute(file, "format", doc.file_type, itself)

        date = meta.get("published_date") or ""
        department = _squash(meta.get("department") or "")
        category = meta.get("category") or ""
        listed = [
            row
            for page in meta.get("linked_from", [])
            for row in rows.get((page, title), [])
            if row[0] == date and row[1] == department
        ]
        if not listed:
            gaps["files_without_list_entry"].append(f"{title}: {doc.canonical_url}")
            continue
        # Several categories share one address, so take the row from the file's own.
        listed.sort(key=lambda row: not (category and category in _heading(row[3])))
        _, _, line, page = listed[0]
        row = Source(page.canonical_url, line, page.fetched_at)
        graph.add_attribute(file, "title", title, row)
        if date:
            graph.add_attribute(file, "date", date, row)
        else:
            gaps["files_without_date"].append(title)
        type, in_title = type_of(title, category)
        if type:
            # From the category, the evidence is the heading of the list it is in.
            heading = Source(page.canonical_url, _heading(page), page.fetched_at)
            graph.add_attribute(file, "type", type, row if in_title else heading)
        else:
            gaps["files_without_type"].append(title)

        about = units.named_in(title)
        for unit in about:
            graph.relate(file, "ABOUT", unit, row)
        if department:
            issuer = units.named(department) or _office_id(department)
            if issuer not in graph.entities:
                graph.add_entity(issuer, department, row)
            graph.relate(file, "ISSUED_BY", issuer, row)
        elif not about:
            gaps["files_without_department"].append(title)
    return gaps
