"""Files join CUET's graph with only what the site's own lists say of them."""

from __future__ import annotations

import pytest

from engine.contracts.documents import CleanDocument, content_hash, make_doc_id
from engine.crawler.cuet.graph_files import add_files, type_of
from engine.knowledge.file_labels import TYPES, Units
from engine.knowledge.graph import Graph, Source

SITE = "https://cuet.ac.bd"
LIST = "/notices/all-notice"
HEAD = "# Student Notices\n\n| Date | Notice | Department |\n| --- | --- | --- |\n"


def _doc(url: str, text: str, file_type: str = "html", title: str = "t", **meta):
    return CleanDocument(
        doc_id=make_doc_id(url + text),
        source_url=url,
        canonical_url=url,
        title=title,
        text=text,
        content_hash=content_hash(text),
        fetched_at="2026-09-09",
        section_path=[],
        meta=meta,
        university_id="cuet",
        file_type=file_type,
        page_type="notice",
    )


def _file(title: str, date: str = "", department: str = "", category: str = "Student Notices"):
    return _doc(
        f"https://app.cuet.ac.bd/{len(title)}{date}.pdf",
        f"\n\nOpening words of {title}\n\nMore",
        "pdf",
        title,
        published_date=date,
        department=department,
        category=category,
        linked_from=[SITE + LIST],
    )


@pytest.fixture
def graph():
    graph = Graph("cuet")
    page = Source(SITE, "Departments", "2026-09-09")
    for id, name in {
        "department:EEE": "Electrical and Electronic Engineering",
        "department:CE": "Civil Engineering",
        "department:ME": "Mechanical Engineering",
        "department:BME": "Biomedical Engineering",
        "department:Architecture": "Architecture",
        "department:Chemistry": "Department of Chemistry",
        "department:cse": "Computer Science & Engineering",
        "institute:IICT": "Institute of Information and Communication Technology",
    }.items():
        graph.add_entity(id, name, page)
        graph.add_attribute(id, "code", id.split(":")[1], page)
    return graph


def _site(*rows: str, split: int | None = None):
    """The list page, and home. A long list is several documents at one address."""
    parts = [rows] if split is None else [rows[:split], rows[split:]]
    lists = [_doc(SITE + LIST, HEAD + "\n".join(part)) for part in parts]
    return [_doc(SITE, "Departments"), *lists]


def test_a_file_is_described_by_its_row_in_the_list(graph):
    row = "| 2026-09-01 | EEE 22 Batch class routine | Registrar |"
    file = _file("EEE 22 Batch class routine", "2026-09-01", "Registrar")
    docs = [*_site(row), file]
    gaps = add_files(graph, docs)

    id = f"file:{file.doc_id}"
    values = {key: value for (e, key), (value, _) in graph.attributes.items() if e == id}
    assert values == {
        "title": file.title,
        "format": "pdf",
        "type": "class_routine",
        "date": "2026-09-01",
    }
    assert graph.attributes[id, "date"][1] == Source(SITE + LIST, row, "2026-09-09")
    assert graph.entities[id][2].url == file.canonical_url
    assert (id, "ABOUT", "department:EEE") in graph.relationships
    assert (id, "ISSUED_BY", "office:registrar") in graph.relationships
    assert not any(gaps.values())
    assert graph.check(docs) == []


def test_evidence_is_found_on_every_part_of_a_split_list(graph):
    rows = ["| 2026-09-01 | First notice |  |", "| 2026-08-01 | Second notice |  |"]
    files = [_file("First notice", "2026-09-01"), _file("Second notice", "2026-08-01")]
    docs = [*_site(*rows, split=1), *files]
    gaps = add_files(graph, docs)
    assert gaps["files_without_list_entry"] == []
    assert graph.check(docs) == []


def test_same_title_twice_keeps_each_files_own_date(graph):
    rows = [
        "| 2026-09-01 | Class routine | Registrar |",
        "| 2025-01-01 | Class routine | Library |",
    ]
    new, old = (
        _file("Class routine", "2026-09-01", "Registrar"),
        _file("Class routine", "2025-01-01", "Library"),
    )
    add_files(graph, [*_site(*rows), new, old])
    assert graph.attributes[f"file:{old.doc_id}", "date"][0] == "2025-01-01"
    assert (f"file:{old.doc_id}", "ISSUED_BY", "office:library") in graph.relationships
    assert (f"file:{new.doc_id}", "ISSUED_BY", "office:library") not in graph.relationships


def test_what_the_site_does_not_say_is_reported_and_left_out(graph):
    unlisted = _file("Exam routine", "2026-09-01", "Registrar")
    vague = _file("Emergency Contacts")
    gaps = add_files(graph, [*_site("|  | Emergency Contacts |  |"), unlisted, vague])
    assert len(gaps["files_without_list_entry"]) == 1
    assert (f"file:{unlisted.doc_id}", "date") not in graph.attributes
    for gap in ("files_without_type", "files_without_date", "files_without_department"):
        assert gaps[gap] == ["Emergency Contacts"]


@pytest.mark.parametrize(
    ("title", "units"),
    [
        ("Examination Notice for the Department of Architecture", ["department:Architecture"]),
        ("Notice for ARCH Level-5", ["department:Architecture"]),
        ("22 Batch ME, CSE & BME L-3", ["department:BME", "department:ME", "department:cse"]),
        ("20 Batch_EEE_L-4", ["department:EEE"]),
        ("Dept. of Electrical & Electronic Engineering", ["department:EEE"]),
        ("Biomedical Engineering routine", ["department:BME"]),
        ("PG. Dip. in ICT course registration", ["institute:IICT"]),
        ("Please send me the M.E. form", []),
        ("Notice for all students", []),
        ("Research Assistant-Civil (walk-in-interview)", ["department:CE"]),
        ("Research Assistant- Mechanical (walk-in-interview)", ["department:ME"]),
        ("Arch L-2, T-1 Final Examination", ["department:Architecture"]),
        ("Daily works form-Resident- Electrical", []),
        ("Notice of Electrical Dept.", ["department:EEE"]),
        ("Tender for Civil Works", []),
        ("Tender - Civil works", []),
        ("Seminar on Computer Architecture", []),
        ("PLEASE CONTACT ME", []),
        ("PG Dip, EEE & CSE exam schedule at ICT lab", ["department:EEE", "department:cse"]),
    ],
)
def test_departments_named_in_a_title(graph, title, units):
    known = [(id, name, id.split(":")[1]) for id, (_, name, _) in graph.entities.items()]
    assert Units(known).named_in(title) == units


@pytest.mark.parametrize(
    ("title", "category", "type"),
    [
        ("HEAT Project notice", "Appointments", "job"),
        ("Final Result for Post-Graduation Admission 2024-25", "", "admission_list"),
        ("Selected Candidates for PG. Dip (ICT)", "", "admission_list"),
        ("CUET Undergraduate Admission Circular", "", "admission"),
        ("Ph.D Result of EEE Dept.", "", "result"),
        ("Application Form for Paper Recheck", "", "form"),
        ("Life and Health Insurance Notice", "", ""),
        ("List of selected students for admission PhD", "Scholarship & Financial Aids",
         "admission_list"),
        ("অফিস আদেশ", "", "order"),
        ("সেমিস্টার ফি", "", "fee"),
        ("নি\u09dfোগ বিজ্ঞপ্তি", "", "job"),
        ("20 Batch BME L-3 Self Study Course Registration Notice", "", "course"),
        ("Result of PG. Dip. in ICT 1st semester final examination", "", "result"),
        ("Notice for Exam Form Fill-up", "", "exam"),
        ("Workshop on Survival Skills", "", "opportunity"),
        ("Training on Public Procurement Rules", "", "opportunity"),
        ("Suspension of All Classes for Sports Day", "", "calendar"),
        ("Regarding L-1 students", "Scholarship & Financial Aids", "scholarship"),
    ],
)  # fmt: skip
def test_type_comes_from_the_category_or_the_title(title, category, type):
    assert type_of(title, category)[0] == type
    assert not type or type in TYPES


def test_a_type_from_the_category_quotes_the_list_it_is_in(graph):
    row = "| 2026-09-01 | HEAT Project notice |  |"
    file = _file("HEAT Project notice", "2026-09-01", category="Appointments")
    wrong, right = (
        _doc(SITE + LIST, HEAD.replace("Student", kind) + row)
        for kind in ("Student", "Appointments")
    )
    docs = [_doc(SITE, "Departments"), wrong, right, file]
    add_files(graph, docs)
    type, source = graph.attributes[f"file:{file.doc_id}", "type"]
    assert (type, source.quote) == ("job", "# Appointments Notices")
    assert graph.check(docs) == []


def test_a_title_with_a_pipe_is_still_found_in_the_list(graph):
    file = _file("CUET | Exam notice", "2026-01-01", "Registrar")
    docs = [*_site("| 2026-01-01 | CUET | Exam notice | Registrar |"), file]
    assert add_files(graph, docs)["files_without_list_entry"] == []
    assert graph.attributes[f"file:{file.doc_id}", "type"][0] == "exam"
    assert graph.check(docs) == []
