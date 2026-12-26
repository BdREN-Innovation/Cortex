"""Join CUET's web pages and its downloaded files into one labelled corpus.

The two halves are produced separately and neither is complete alone:

    _shards/*.json     the site's web pages, built from the API and the browser
    documents.jsonl    text extracted from the PDFs and Word files, or
    documents.files.jsonl, a newer reading of them, which is used if present

`--stage merge` writes the web pages to `documents.jsonl` too, which replaces
the extracted text. So this stage writes to a name of its own and refuses to
run when the extracted text is no longer there.

    documents.combined.jsonl          CleanDocument rows, ready to index
    documents.combined.report.json    counts, and every file that has no text

Clearance notices for passports (NOC) are withheld. They print the national ID
numbers and birth dates of staff, their spouses and their children.

Offline and deterministic: the same inputs give byte-identical output.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from engine.contracts.documents import CleanDocument, CrawledPage, content_hash, make_doc_id
from engine.contracts.jsonio import read_jsonl
from engine.knowledge.docling import needs_ocr

from . import config
from .merge import load_shards

log = logging.getLogger(__name__)

UNIVERSITY_ID = "cuet"
OUTPUT = "documents.combined.jsonl"
REPORT = "documents.combined.report.json"
REREAD_FILES = "documents.files.jsonl"  # gitignored: it still holds the NOCs

# First segment of a cuet.ac.bd path -> page_type.
_PAGE_TYPES = {
    "": "home",
    "about": "about",
    "academic-information": "academic",
    "admission": "admission",
    "centers": "center",
    "department": "department",
    "departments": "department",
    "directorate": "office",
    "downloads": "download",
    "event-details": "event",
    "events": "event",
    "faculty": "faculty",
    "fsc": "admission",
    "institutes": "institute",
    "news": "news",
    "news-events": "news",
    "notices": "notice",
    "office": "office",
    "profile": "profile",
    "research": "research",
    "section": "office",
}

# `document_type` in _files/index.json -> page_type.
_FILE_PAGE_TYPES = {
    "alumni_notice": "alumni",
    "download": "download",
    "faculty_profile": "profile",
    "notice": "notice",
    "publication": "research",
    "research": "research",
}

_FILE_TYPES = {".pdf": "pdf", ".doc": "word", ".docx": "word"}

# The heading a file sits under on the site, used in its breadcrumb.
_FILE_SECTIONS = {"notice": "Notices", "download": "Downloads"}


# Every page the browser captured carries the site's menus. The header ends at
# the last bare logo link, the footer starts at the "Academic" link column, and
# a department page has a menu of its own in between.
_HEADER_END = "\n[CUET Logo](/)\n"
_FOOTER = re.compile(r"\n### Academic\n+- \[Academic Calendars\].*", re.S)
_DEPARTMENT_MENU = re.compile(r"##### Departmental Menu\n.*?\n Menu\n", re.S)
_BREADCRUMB = re.compile(r"^- \[Home\]\(/\)\n- .*\n", re.M)
_SIDE_MENU = re.compile(r"^member image\n+(?:- \[.*\n)+\nAcademic Menu Menu\n", re.M)
# Boxes of the latest events and news, repeated at the foot of other pages.
_LATEST = re.compile(r"^(?:Events\n+## Upcoming Events|## News & Media)\n.*", re.M | re.S)
_LATEST_BELONGS_ON = {"home", "event", "news"}
_COUNTDOWN = re.compile(r"^\d+(?:Days|Hours|Minutes|Seconds)\n*", re.M)
_PLACEHOLDER = "Academic Curriculam data is in Progress!"

# The site prints this on nearly every profile, whoever the person is. Left in,
# hundreds of people appear to belong to CSE and to have won its awards.
_PROFILE_FILLER = re.compile(
    r"^(?:- Journal Paper - journal-paper,|The faculty members of the CSE Dept\. publish .*"
    r"|- Conference Paper - conference-paper|- Partnership - partnership|- Mou - mou"
    r"|- Articles)\n*",
    re.M,
)
_EMPTY_RESEARCH = re.compile(r"^## Research\n+(?=## |\Z)", re.M)

_GENERIC_TITLES = {
    "undergraduate",
    "postgraduate",
    "Academic Information | CUET",
    "Chittagong University of Engineering and Technology.",
}


_NOC = re.compile(r"\bNOC\b|\bno objection\b|অনাপত্তি", re.I)
# The second spelling is how some fonts store the same word.
_PASSPORT = re.compile(r"passport|পাসপোর্ট|পাসপাের্ট", re.I)


class MissingFileTextError(SystemExit):
    """The extracted file text is absent, so a combined corpus would be half."""


def page_type_for(url: str, section: str = "") -> str:
    """What a web page is about, from where it sits on the site."""
    if section == "alumni":
        return "alumni"
    parts = [p for p in urlsplit(url).path.split("/") if p]
    first = parts[0] if parts else ""
    if first == "student":
        # /student/organization/<club> beside /student/undergraduate-student,
        # which is the prospective-student page in the Admission menu.
        return "organization" if parts[1:2] == ["organization"] else "admission"
    return _PAGE_TYPES.get(first, "other")


def _clean_page(doc: CleanDocument) -> None:
    """Take the site's own furniture out of a page's text, and name the page."""
    text = doc.text
    if doc.meta.get("source") == "browser":
        text = text[text.rfind(_HEADER_END) + 1 :].removeprefix(_HEADER_END[1:])
        text = _FOOTER.sub("", text)
        for furniture in (_BREADCRUMB, _DEPARTMENT_MENU, _SIDE_MENU, _COUNTDOWN):
            text = furniture.sub("", text)
        events_page = doc.canonical_url.endswith("/student/events")
        if doc.page_type not in _LATEST_BELONGS_ON and not events_page:
            text = _LATEST.sub("", text)
    if doc.page_type == "profile":
        text = _EMPTY_RESEARCH.sub("", _PROFILE_FILLER.sub("", text))
    if _PLACEHOLDER in text:
        text = ""
    if text != doc.text:
        doc.text = text.strip()
        doc.content_hash = content_hash(doc.text)

    if doc.title in _GENERIC_TITLES:
        heading = re.search(r"^#+ +(\S.*)$", doc.text, re.M)
        name = heading[1].strip() if heading else doc.title
        level = urlsplit(doc.canonical_url).path.rsplit("/", 1)[-1]
        if doc.page_type == "department" and level in ("undergraduate", "postgraduate"):
            name = f"{name}: {level} programme"
        doc.title = name


def _label_page(row: dict) -> CleanDocument:
    doc = CleanDocument.from_dict(row)
    doc.university_id = UNIVERSITY_ID
    doc.file_type = "html"
    doc.page_type = page_type_for(doc.canonical_url, doc.meta.get("section", ""))
    _clean_page(doc)
    return doc


def _label_file(doc: CleanDocument, record: dict) -> CleanDocument:
    meta = doc.meta
    kind = record.get("document_type", "")
    doc.university_id = UNIVERSITY_ID
    doc.file_type = _FILE_TYPES.get(Path(urlsplit(doc.canonical_url).path).suffix.lower(), "")
    doc.page_type = _FILE_PAGE_TYPES.get(kind, "other")

    # Extraction titles a file after its name on disk. The title the site gives
    # it is in the metadata, and is what a reader would recognise.
    doc.title = (meta.get("title") or record.get("title") or doc.title).strip()
    section = _FILE_SECTIONS.get(kind)
    trail = [section, meta.get("category")] if section else [meta.get("category")]
    path: list[str] = []
    for part in [*trail, doc.title]:
        if part and part not in path:
            path.append(part)
    doc.section_path = path

    doc.meta = {
        **meta,
        # The page to send a reader to, beside the file itself.
        "linked_from": record.get("linked_from", []),
        "local_path": record.get("local", ""),
        "published_date": record.get("published_date") or "",
        # The same, by the name that every site's index keeps it under.
        "published": record.get("published_date") or "",
    }
    return doc


def is_passport_noc(doc: CleanDocument) -> bool:
    """A blank form may mention a passport, and is kept. An NOC whose text came
    out as gibberish cannot be checked, so it is withheld too."""
    if _PASSPORT.search(doc.title + doc.text):
        return bool(_NOC.search(doc.title + doc.text))
    return bool(_NOC.search(doc.title)) and needs_ocr(doc.text, is_picture=True)


def _drop_duplicates(docs: list[CleanDocument]) -> tuple[list[CleanDocument], list[dict]]:
    """Keep one of each identical text, remembering the other addresses.

    It is as new as the newest of them, and has no date if one of them has none.
    """
    kept: dict[str, CleanDocument] = {}
    dropped = []
    for doc in sorted(docs, key=lambda d: d.canonical_url):
        first = kept.setdefault(doc.content_hash, doc)
        if first is not doc:
            first.meta = {
                **first.meta,
                "also_at": [*first.meta.get("also_at", []), doc.canonical_url],
            }
            days = [d.meta.get("published") or "" for d in (first, doc)]
            if any(days):
                first.meta["published"] = max(days) if all(days) else ""
            dropped.append({"url": doc.canonical_url, "same_text_as": first.canonical_url})
    return list(kept.values()), dropped


def _file_records(out: Path, shards: list[dict]) -> dict[str, dict]:
    """The downloader's index, plus what the site's own lists say of each file."""
    records = json.loads((out / "_files" / "index.json").read_text(encoding="utf-8"))
    listed: dict[str, dict] = {}
    for found in (row for shard in shards for row in shard.get("found_files", [])):
        seen = listed.setdefault(found["url"], {})
        for key in ("title", "category", "department", "published_date"):
            if found.get(key) and not seen.get(key):
                seen[key] = found[key]
    return {r["url"]: {**listed.get(r["url"], {}), **r} for r in records}


def write_file_list(out: Path | None = None) -> dict:
    """`_files/pages.jsonl`: every downloaded file worth reading, for `engine extract`.

    Files the site itself titles as NOCs are left off, so they are never read.
    """
    out = out or config.OUT
    pages, skipped, absent = [], 0, 0
    for url, record in sorted(_file_records(out, load_shards(out)).items()):
        path = out / (record.get("local") or "")
        if not path.is_file():
            absent += 1
            continue
        if _NOC.search(record.get("title") or ""):
            skipped += 1
            continue
        saved = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        doc_id = make_doc_id(url)
        keys = ("document_type", "title", "category", "department")
        pages.append(
            CrawledPage(
                page_id=doc_id,
                url=url,
                canonical_url=url,
                status=200,
                content_type=record.get("content_type") or "",
                content_path=path.name,
                fetched_at=saved.isoformat(),
                parent_url=(record.get("linked_from") or [""])[0],
                meta={key: record[key] for key in keys if record.get(key)},
            )
        )
    with (out / "_files" / "pages.jsonl").open("w", encoding="utf-8") as handle:
        for page in pages:
            handle.write(json.dumps(page.__dict__, ensure_ascii=False) + "\n")
    log.info("file-list: %d to read, %d NOC(s) skipped, %d not here", len(pages), skipped, absent)
    return {"files": len(pages), "nocs_skipped": skipped, "not_here": absent}


def run(out: Path | None = None) -> dict:
    """Write the combined corpus and its report. Returns the report."""
    out = out or config.OUT
    shards = load_shards(out)
    records = _file_records(out, shards)

    pages = {
        row["doc_id"]: _label_page(row) for shard in shards for row in shard.get("documents", [])
    }
    empty = sorted(page.canonical_url for page in pages.values() if not page.text)
    pages = {doc_id: page for doc_id, page in pages.items() if page.text}

    text_path = out / REREAD_FILES
    if not text_path.exists():
        log.warning("no %s: using the older text of the files in documents.jsonl", REREAD_FILES)
        text_path = out / "documents.jsonl"
    extracted = read_jsonl(text_path, factory=CleanDocument.from_dict) if text_path.exists() else []
    files = {
        doc.doc_id: _label_file(doc, records[doc.source_url])
        for doc in extracted
        if doc.source_url in records
    }
    if not files:
        raise MissingFileTextError(
            f"{text_path} holds no text from downloaded files. `--stage merge` "
            "overwrites it with web pages only. Bring the extracted text back with\n"
            f"    git restore {text_path}\n"
            "and run this stage again."
        )

    withheld = sorted(
        {doc.source_url for doc in files.values() if is_passport_noc(doc)}
        | {url for url, record in records.items() if record.get("withheld")}
        # Skipped when the files were read, so there is no text to look at.
        | {
            url
            for url, record in records.items()
            if _NOC.search(record.get("title") or "") and make_doc_id(url) not in files
        }
    )
    files = {id: doc for id, doc in files.items() if doc.source_url not in withheld}

    clash = sorted(pages.keys() & files.keys())
    if clash:
        raise ValueError(f"doc_id used by both a page and a file: {', '.join(clash[:5])}")

    docs, duplicates = _drop_duplicates([*pages.values(), *files.values()])
    docs.sort(key=lambda d: d.doc_id)
    problems = [f"{d.canonical_url}: {p}" for d in docs for p in d.validate()]
    if problems:
        raise ValueError(f"{len(problems)} invalid document(s):\n  " + "\n  ".join(problems[:10]))

    have_text = {d.source_url for d in files.values()}
    missing = [
        {
            "url": url,
            "document_type": record.get("document_type", ""),
            "reason": "no extracted text" if record.get("downloaded") else "not downloaded",
        }
        for url, record in sorted(records.items())
        if url not in have_text and url not in withheld
    ]
    report = {
        "university_id": UNIVERSITY_ID,
        "documents": len(docs),
        "web_pages": sum(d.file_type == "html" for d in docs),
        "files": sum(d.file_type != "html" for d in docs),
        "by_file_type": dict(sorted(Counter(d.file_type for d in docs).items())),
        "by_page_type": dict(sorted(Counter(d.page_type for d in docs).items())),
        "unlabelled": [d.canonical_url for d in docs if not d.file_type or d.page_type == "other"],
        "pages_without_content": empty,
        "passport_nocs_withheld": withheld,
        "duplicates_dropped": duplicates,
        "files_without_text_by_reason": dict(sorted(Counter(m["reason"] for m in missing).items())),
        "files_without_text": missing,
    }

    with (out / OUTPUT).open("w", encoding="utf-8") as handle:
        for doc in docs:
            handle.write(json.dumps(doc.__dict__, ensure_ascii=False) + "\n")
    (out / REPORT).write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    log.info(
        "combine: %d documents (%d web pages, %d files), %d duplicate(s) dropped, "
        "%d file(s) without text -> %s",
        report["documents"],
        report["web_pages"],
        report["files"],
        len(duplicates),
        len(missing),
        OUTPUT,
    )
    return report
