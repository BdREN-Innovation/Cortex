"""CUET's graph says only what a page says, and reports what no page does."""

from __future__ import annotations

import sqlite3

import pytest

from engine.contracts.documents import CleanDocument, content_hash, make_doc_id
from engine.contracts.jsonio import write_jsonl
from engine.crawler.cuet import combine, graph
from engine.knowledge.graph import Graph, Source

SITE = "https://cuet.ac.bd"

FACULTIES = """Faculty of[Science](/faculty/science)

##### [Science](/faculty/science)

###### [Dr. Dean](/profile/faculty-member/dean)

- [Physics](/department/PHY)

- [Nuclear Engineering](/department/NE)

[Faculty Details](/faculty/science)

### Faculties and Institutes

- [Departments](/departments)
"""
INSTITUTES = "## Institutes\n\n#### [Institute of Energy Technology](/centers/IET)\n"


def _doc(path: str, text: str, page_type: str = "other", university: str = "cuet"):
    url = SITE + path
    return CleanDocument(
        doc_id=make_doc_id(url),
        source_url=url,
        canonical_url=url,
        title="t",
        text=text,
        content_hash=content_hash(text),
        fetched_at="2026-09-09",
        section_path=[],
        meta={},
        university_id=university,
        file_type="html",
        page_type=page_type,
    )


def _person(slug: str, name: str, *facts: str, bio: str = ""):
    text = "\n\n".join([f"# {name}", *facts, bio])
    return _doc(f"/profile/faculty-member/{slug}", text, "profile")


def _unit(path: str, head: str, email: str):
    return _doc(
        path, f"## About\n\nText\n\n## Head\n\n{head} — {email}\n\n## Contact", "department"
    )


@pytest.fixture
def site():
    return [
        _doc("", "Welcome To\n\n# Chittagong University of Engineering & Technology", "home"),
        _doc("/faculty", FACULTIES, "faculty"),
        _doc("/institutes", INSTITUTES, "institute"),
        _unit("/faculty/science", "Dr. Dean", "dean@x.bd"),
        _unit("/department/PHY", "Dr. Head", "Head@x.bd"),
        # A head whose own department is another one.
        _unit("/department/NE", "Dr. Away", "away@x.bd"),
        _unit("/institutes/IET", "Dr. Nobody", "nobody@x.bd"),
        _person(
            "dean",
            "Dr. Dean",
            "Designation: Dean of Faculty",
            "Department: Physics",
            "Email: dean@x.bd",
        ),
        _person(
            "head",
            "Dr.  Head",
            "Designation: Department Head",
            "Department: Physics",
            "Email: head@x.bd",
        ),
        _person(
            "away",
            "Dr. Away",
            "Designation: Department Head",
            "Department: Physics",
            "Email: away@x.bd",
        ),
        _person(
            "old",
            "Same Name",
            "Designation: Professor",
            "Department: Physics",
            "Email: old@x.bd",
            "Status: retired",
        ),
        _person(
            "iet",
            "Same Name",
            "Designation: Lecturer",
            "Department: Institute of Energy Technology",
            "Status: running",
        ),
        _person(
            "lost",
            "Lost",
            "Designation: Lecturer",
            "Status: running",
            bio="He taught before.\n\nDepartment: Physics",
        ),
        _person("odd", "Odd", "Designation: Lecturer", "Department: Alchemy"),
    ]


def test_units_and_people_are_linked(site):
    built, _ = graph.build(site)
    assert built.relationships.keys() == {
        ("faculty:science", "PART_OF", "university:cuet"),
        ("institute:IET", "PART_OF", "university:cuet"),
        ("department:PHY", "PART_OF", "faculty:science"),
        ("department:NE", "PART_OF", "faculty:science"),
        ("person:dean", "WORKS_IN", "department:PHY"),
        ("person:head", "WORKS_IN", "department:PHY"),
        ("person:away", "WORKS_IN", "department:PHY"),
        ("person:old", "WORKED_IN", "department:PHY"),
        ("person:iet", "WORKS_IN", "institute:IET"),
        ("person:dean", "HEADS", "faculty:science"),
        ("person:head", "HEADS", "department:PHY"),
        ("person:away", "HEADS", "department:NE"),
    }
    assert built.entities["person:head"][1] == "Dr. Head"


def test_what_the_site_does_not_say_is_reported_not_guessed(site):
    built, gaps = graph.build(site)
    assert gaps["people_without_department"] == ["Lost"]  # its biography is not a field
    assert gaps["people_in_unknown_department"] == ["Odd: Alchemy"]
    assert gaps["heads_without_profile"] == ["institute:IET: Dr. Nobody"]
    assert gaps["people_without_rank"] == ["Dr. Away", "Dr. Dean", "Dr. Head"]
    assert gaps["head_disagreements"] == []
    # "Department Head" is a post, never passed off as a rank.
    assert built.attributes["person:head", "position"][0] == "Department Head"
    assert ("person:head", "rank") not in built.attributes


def test_pages_that_name_different_deans_are_reported(site):
    site[3] = _unit("/faculty/science", "Dr. Head", "head@x.bd")
    _, gaps = graph.build(site)
    assert len(gaps["head_disagreements"]) == 1


def test_a_missing_listing_page_stops_the_build(site):
    with pytest.raises(ValueError, match="/faculty"):
        graph.build([doc for doc in site if doc.page_type != "faculty"])


def test_a_quote_that_is_not_on_its_page_is_refused():
    page = _doc("/a", "Name: X")
    built = Graph("cuet")
    built.add_entity("person:x", "X", Source(page.canonical_url, "Name: Y", ""))
    built.add_attribute("person:gone", "email", "e", Source(page.canonical_url, "Name: X", ""))
    problems = built.check([page])
    assert len(problems) == 2
    assert "quote is not on" in problems[0] and "no such entity" in problems[1]


def test_a_page_of_another_university_is_no_source():
    page = _doc("/a", "Name: X", university="buet")
    built = Graph("cuet")
    built.add_entity("person:x", "X", Source(page.canonical_url, "Name: X", ""))
    assert "not a page of cuet" in built.check([page])[0]


def test_the_database_answers_and_keeps_universities_apart(site, tmp_path):
    write_jsonl(tmp_path / combine.OUTPUT, [doc.__dict__ for doc in site])
    graph.run(tmp_path)
    graph.run(tmp_path)  # a second run replaces the first
    db = sqlite3.connect(tmp_path / graph.OUTPUT)
    db.execute("PRAGMA foreign_keys = ON")
    query = """SELECT p.name, r.source_url FROM relationships r
        JOIN entities p ON p.university_id = r.university_id AND p.id = r.subject_id
        JOIN attributes a ON a.university_id = r.university_id AND a.entity_id = r.object_id
        WHERE r.university_id = 'cuet' AND r.relation = 'HEADS' AND a.key = 'code'
          AND a.value = 'phy'"""
    assert db.execute(query).fetchall() == [("Dr. Head", f"{SITE}/department/PHY")]
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO relationships VALUES "
            "('buet', 'person:head', 'HEADS', 'department:PHY', 'u', 'q', '')"
        )
    db.close()


def test_the_corpus_must_be_combined_first(tmp_path):
    with pytest.raises(SystemExit, match="combine"):
        graph.run(tmp_path)
