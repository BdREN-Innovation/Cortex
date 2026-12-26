"""Build CUET's graph of people, departments, faculties and files.

Reads `documents.combined.jsonl` and writes `graph.sqlite` and
`graph.report.json`. No model is involved: the pages state these facts in fixed
places, so they are parsed, and whatever cannot be resolved is reported.

    (faculty|institute) PART_OF university      department PART_OF faculty
    person WORKS_IN (department|institute)      WORKED_IN once retired
    person HEADS (department|faculty|institute)

Institutes are here only because some people name one as their department.
Downloaded files are added by `graph_files`, which has their part of the schema.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

from engine.contracts.documents import CleanDocument
from engine.contracts.jsonio import read_jsonl
from engine.knowledge.graph import Graph, Source

from . import combine, config, graph_files

log = logging.getLogger(__name__)

OUTPUT = "graph.sqlite"
REPORT = "graph.report.json"
UNIVERSITY = "university:cuet"
UNIVERSITY_NAME = "Chittagong University of Engineering & Technology"

RANKS = {"Professor", "Associate Professor", "Assistant Professor", "Lecturer"}

_FIELD = re.compile(r"(Designation|Department|Email|Phone|Room|Status): *(.*)")
_FACULTY_BLOCK = re.compile(
    r"^##### \[(?P<name>[^\]]+)\]\(/faculty/(?P<slug>[^)]+)\)\n.*?(?=^\[Faculty Details\])",
    re.M | re.S,
)
_DEAN = re.compile(r"^###### \[[^\]]+\]\(/profile/faculty-member/([^)]+)\)", re.M)
_DEPARTMENT = re.compile(r"^- \[([^\]]+)\]\(/department/([^)/]+)\)", re.M)
# The /institutes page links each one under /centers/, though it lives at /institutes/.
_INSTITUTE = re.compile(r"^#### \[([^\]]+)\]\(/(?:institutes|centers)/([^)/]+)\)", re.M)
_HEAD = re.compile(r"^## Head\n+(?P<name>.+?) — (?P<email>\S+@\S+)$", re.M)


def _squash(text: str) -> str:
    return " ".join(text.split())


def _source(doc: CleanDocument, quote: str) -> Source:
    return Source(doc.canonical_url, quote.strip(), doc.fetched_at)


def _profile_fields(text: str) -> tuple[str, dict[str, tuple[str, str]]]:
    """A profile's heading line, and its facts as key -> (value, line).

    The facts come straight after the name. Reading stops at the first other
    line, so nothing in a person's biography is taken for one of them.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].startswith("# "):
        return "", {}
    fields = {}
    for line in lines[1:]:
        match = _FIELD.fullmatch(line.strip())
        if not match:
            break
        if match[2].strip():
            fields[match[1]] = (match[2].strip(), line)
    return lines[0], fields


def _add_units(graph: Graph, pages: dict[str, CleanDocument]) -> dict[str, str]:
    """Faculties, departments and institutes. Returns the dean each faculty lists."""
    home, faculties, institutes = pages[""], pages["/faculty"], pages["/institutes"]
    graph.add_entity(UNIVERSITY, UNIVERSITY_NAME, _source(home, UNIVERSITY_NAME))
    deans = {}
    for block in _FACULTY_BLOCK.finditer(faculties.text):
        faculty = f"faculty:{block['slug']}"
        line = _source(faculties, block[0].split("\n", 1)[0])
        graph.add_entity(faculty, _squash(block["name"]), line)
        graph.relate(faculty, "PART_OF", UNIVERSITY, line)
        if dean := _DEAN.search(block[0]):
            deans[faculty] = f"person:{dean[1]}"
        for name, slug in _DEPARTMENT.findall(block[0]):
            department = f"department:{slug}"
            line = _source(faculties, f"[{name}](/department/{slug})")
            graph.add_entity(department, _squash(name), line)
            graph.add_attribute(department, "code", slug, line)
            # The whole block: one line of it does not say which faculty.
            graph.relate(department, "PART_OF", faculty, _source(faculties, block[0]))
    for match in _INSTITUTE.finditer(institutes.text):
        institute = f"institute:{match[2]}"
        if institute not in graph.entities:
            line = _source(institutes, match[0])
            graph.add_entity(institute, _squash(match[1]), line)
            graph.add_attribute(institute, "code", match[2], line)
            graph.relate(institute, "PART_OF", UNIVERSITY, line)
    return deans


def build(documents: list[CleanDocument]) -> tuple[Graph, dict[str, list[str]]]:
    """The graph, and what the pages left unanswered or disagree about."""
    # The main site only: the alumni site has a home page and an /about too.
    host = urlsplit(config.SITE).netloc
    everything = documents
    documents = [
        doc
        for doc in documents
        if doc.file_type == "html" and urlsplit(doc.canonical_url).netloc == host
    ]
    pages = {urlsplit(doc.canonical_url).path.rstrip("/"): doc for doc in documents}
    if absent := [path or "/" for path in ("", "/faculty", "/institutes") if path not in pages]:
        raise ValueError(f"the corpus has no {' or '.join(absent)} page")

    graph = Graph(combine.UNIVERSITY_ID)
    gaps: dict[str, list[str]] = {
        "profiles_not_read": [],
        "people_without_department": [],
        "people_in_unknown_department": [],
        "people_without_rank": [],
        "units_without_page": [],
        "units_without_head": [],
        "heads_without_profile": [],
        "head_disagreements": [],
        "position_without_unit": [],
    }
    deans = _add_units(graph, pages)
    units = {name: id for id, (kind, name, _) in graph.entities.items() if kind != "university"}

    by_email = {}
    for doc in sorted(documents, key=lambda d: d.canonical_url):
        if doc.page_type != "profile":
            continue
        heading, fields = _profile_fields(doc.text)
        name = _squash(heading.removeprefix("#"))
        if not name or not fields:
            gaps["profiles_not_read"].append(doc.canonical_url)
            continue
        person = f"person:{urlsplit(doc.canonical_url).path.rsplit('/', 1)[-1]}"
        graph.add_entity(person, name, _source(doc, heading))
        for key, (value, line) in fields.items():
            if key == "Department":
                continue
            if key == "Designation":
                # The site shows one title each. For a head, dean or director it
                # is the post, which hides the rank and does not say of what.
                key = "rank" if value in RANKS else "position"
            graph.add_attribute(person, key.lower(), value, _source(doc, line))
        if (person, "rank") not in graph.attributes:
            gaps["people_without_rank"].append(name)
        if "Email" in fields:
            by_email[fields["Email"][0].lower()] = person

        department, line = fields.get("Department", ("", ""))
        if not department:
            gaps["people_without_department"].append(name)
        elif unit := units.get(_squash(department)):
            retired = fields.get("Status", ("",))[0] == "retired"
            # The status line is part of the evidence, so quote through to it.
            quote = doc.text[doc.text.index(line) :]
            if "Status" in fields:
                status = fields["Status"][1]
                quote = quote[: quote.index(status) + len(status)]
            else:
                quote = line
            graph.relate(person, "WORKED_IN" if retired else "WORKS_IN", unit, _source(doc, quote))
        else:
            gaps["people_in_unknown_department"].append(f"{name}: {department}")

    heads = {}
    for unit in sorted(units.values()):
        kind, slug = unit.split(":", 1)
        path = f"/{'institutes' if kind == 'institute' else kind}/{slug}"
        if path not in pages:
            gaps["units_without_page"].append(unit)
            continue
        head = _HEAD.search(pages[path].text)
        if not head:
            gaps["units_without_head"].append(unit)
            continue
        person = by_email.get(head["email"].lower())
        if not person:
            gaps["heads_without_profile"].append(f"{unit}: {_squash(head['name'])}")
            continue
        heads[unit] = person
        graph.relate(person, "HEADS", unit, _source(pages[path], head[0]))

    for faculty, dean in deans.items():
        if heads.get(faculty) != dean:
            gaps["head_disagreements"].append(
                f"{faculty}: its page says {heads.get(faculty)}, /faculty says {dean}"
            )
    for (person, key), (value, _) in graph.attributes.items():
        if key == "position" and person not in heads.values():
            gaps["position_without_unit"].append(f"{graph.entities[person][1]}: {value}")

    gaps |= graph_files.add_files(graph, everything)

    if problems := graph.check(everything):
        raise ValueError(f"{len(problems)} unsupported fact(s):\n  " + "\n  ".join(problems[:10]))
    return graph, gaps


def run(out: Path | None = None) -> dict:
    """Write the graph and its report. Returns the report."""
    out = out or config.OUT
    corpus = out / combine.OUTPUT
    if not corpus.exists():
        raise SystemExit(f"{corpus} is missing. Run `--stage combine` first.")
    graph, gaps = build(list(read_jsonl(corpus, factory=CleanDocument.from_dict)))
    graph.save(out / OUTPUT)
    report = {"university_id": graph.university_id, **graph.counts(), "gaps": gaps}
    (out / REPORT).write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    log.info("graph: %s, %s -> %s", report["entities"], report["relationships"], OUTPUT)
    return report
