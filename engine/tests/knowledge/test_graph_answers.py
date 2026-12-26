"""The graph answers what it holds, with sources, and nothing else."""

from __future__ import annotations

import pytest

from engine.cli.main import main
from engine.contracts.retrieval import RetrievedChunk
from engine.knowledge.graph import Graph, Source
from engine.knowledge.graph_answers import GraphAnswers
from engine.knowledge.rag import REFUSAL_TEXT, answer

UNITS = {
    "faculty:sci": ("Science & Technology", None),
    "faculty:mech": ("Mechanical and Manufacturing Eng.", None),
    "department:ME": ("Mechanical Engineering", "faculty:mech"),
    "department:cse": ("Computer Science & Engineering", "faculty:sci"),
    "department:Chemistry": ("Department of Chemistry", "faculty:sci"),
    "institute:IEER": ("Institute of Earthquake Engineering Research", None),
}
PEOPLE = {  # slug: name, title, unit, head of, status
    "dhar": ("Dr. Pranab Kumar Dhar", "Department Head", "department:cse", "department:cse", ""),
    "nur": ("Dr. Nur Alam", "Department Head", "department:cse", "department:ME", ""),
    "dean": ("Dr. Abu Kauser", "Dean of Faculty", "department:Chemistry", "faculty:sci", ""),
    "vc": ("Dr. Sayem", "Vice Chancellor", "department:ME", None, ""),
    "deb": ("Prof. Kaushik Deb", "Professor", "department:cse", None, ""),
    "old": ("Iqbal Sarker", "Professor", "department:cse", None, "retired"),
    "israt1": ("Israt Jahan", "Lecturer", "department:cse", None, ""),
    "israt2": ("Israt Jahan", "Lecturer", "department:ME", None, "on_leave"),
    "alone": ("Farhad Uddin", "Lecturer", None, None, ""),
}


@pytest.fixture
def path(tmp_path):
    graph = Graph("cuet")

    def said(where: str, quote: str) -> Source:
        return Source(f"https://cuet.ac.bd/{where}", quote, "2026-09-09T18:07:21Z")

    top = "university:cuet"
    graph.add_entity(top, "Chittagong University of Engineering & Technology", said("", "CUET"))
    for id, (name, parent) in UNITS.items():
        graph.add_entity(id, name, said("faculty", name))
        if not id.startswith("faculty"):
            graph.add_attribute(id, "code", id.split(":")[1], said("faculty", id))
        graph.relate(id, "PART_OF", parent or top, said("faculty", f"{name} in {parent}"))
    for slug, (name, title, unit, heads, status) in PEOPLE.items():
        person = f"person:{slug}"
        graph.add_entity(person, name, said(slug, f"# {name}"))
        key = "rank" if title in ("Professor", "Lecturer") else "position"
        graph.add_attribute(person, key, title, said(slug, f"Designation: {title}"))
        graph.add_attribute(person, "email", f"{slug}@x.bd", said(slug, f"Email: {slug}@x.bd"))
        if status:
            graph.add_attribute(person, "status", status, said(slug, f"Status: {status}"))
        if unit:
            relation = "WORKED_IN" if status == "retired" else "WORKS_IN"
            graph.relate(person, relation, unit, said(slug, f"Department: {unit}"))
        if heads:
            graph.relate(person, "HEADS", heads, said(heads, f"Head: {name}"))
    graph.save(tmp_path / "graph.sqlite")
    return tmp_path / "graph.sqlite"


@pytest.fixture
def graph(path):
    return GraphAnswers.open(path)


@pytest.mark.parametrize(
    "question, expected",
    [
        ("Who heads CSE?", "Dr. Pranab Kumar Dhar is Head of Computer Science & Engineering [1]."),
        ("who is the head of the department of computer science", "Pranab Kumar Dhar is Head"),
        ("WHO IS THE HEAD OF CSE", "Pranab Kumar Dhar is Head"),
        ("Who is the head of ME?", "Dr. Nur Alam is Head of Mechanical Engineering"),
        ("head of mechanical", "Dr. Nur Alam is Head of Mechanical Engineering"),
        ("Who is the dean of science and technology?", "Dr. Abu Kauser is Dean of"),
        ("dean of Mechanical and Manufacturing Eng.", "names no head for Mechanical and"),
        ("CSE head's email", "- Email: dhar@x.bd [2]"),
        ("What is the e-mail of Dr. Nur Alam?", "- Email: nur@x.bd"),
        ("phone number of Nur Alam", "- Phone: none on the website"),
        ("Who is the VC of CUET?", "Dr. Sayem is Vice Chancellor of CUET [1]."),
        ("Which faculty is CSE under?", "is in the faculty Science & Technology [1]."),
        ("How many departments are there at CUET?", "3 departments at CUET:"),
        ("departments in the faculty of science and technology", "2 departments in Science"),
        ("list all deans", "Dr. Abu Kauser is Dean of Science & Technology"),
        ("who is Iqbal Sarker", "is retired from Computer Science & Engineering"),
        ("who is Farhad Uddin", "has no department on the website"),
    ],
)
def test_questions_it_answers(graph, question, expected):
    found = graph.answer(question)
    assert expected in found.text
    assert found.citations and not found.refused
    assert "As of 9 September 2026" in found.text


@pytest.mark.parametrize(
    "question",
    [
        "Who was the head of CSE in 2015?",
        "former head of CSE",
        "Who is the head of CSE at BUET?",
        "Who is the head of the CSE lab?",
        "Who is the pro vice chancellor?",
        "Who is the head of research?",  # not the institute whose name ends in Research
        "Who is the dean of CSE?",  # departments have no dean
        "Who is the head of me?",
        "How many students are in CSE?",
        "What is the admission fee of CSE?",
        "Which professors of CSE work on robotics?",
        "email of CSE",
        "tell me about CSE",
        "CSE বিভাগের প্রধান কে?",
        "Who is Mohammad?",
        "",
    ],
)
def test_questions_it_leaves_alone(graph, question):
    assert graph.answer(question) is None


def test_a_head_from_another_department_is_not_called_head_of_their_own(graph):
    text = graph.answer("who is Nur Alam").text
    assert "Head of Mechanical Engineering" in text
    assert "works in Computer Science & Engineering" in text
    assert "Department Head" not in text


def test_people_who_share_a_name_are_all_given_unless_the_department_settles_it(graph):
    both = graph.answer("email of Israt Jahan").text
    assert "2 people match" in both and "israt1@x.bd" in both and "israt2@x.bd" in both
    assert "On leave" in both
    one = graph.answer("email of Israt Jahan of ME").text
    assert "israt2@x.bd" in one and "israt1@x.bd" not in one


def test_a_count_by_rank_names_those_whose_rank_is_unknown(graph):
    text = graph.answer("How many professors are in CSE?").text
    assert "lists 1 Professor in" in text and "Kaushik Deb" in text
    assert "Iqbal Sarker" not in text  # retired
    unknown = text.split("no rank:")[1]
    assert "Pranab Kumar Dhar" in unknown and "Nur Alam" in unknown


def test_each_marker_points_at_the_source_that_says_it(graph):
    found = graph.answer("CSE head email")
    assert [c.quote for c in found.citations] == ["Head: Dr. Pranab Kumar Dhar", "Email: dhar@x.bd"]
    assert found.citations[0].canonical_url == "https://cuet.ac.bd/department:cse"


class FakeIndex:
    def __init__(self, university_id="cuet"):
        self.university_id = university_id
        self.asked = []

    def retrieve(self, question, top_k=5):
        self.asked.append(question)
        return [RetrievedChunk("c", "d", "The fee is 100.", 1.0, university_id="cuet")]


def test_other_questions_go_to_the_index(graph):
    index = FakeIndex()
    assert answer("Who heads CSE?", index, graph=graph).provider == "graph"
    assert index.asked == []
    assert answer("What is the fee?", index, graph=graph).text == "The fee is 100."


def test_without_an_index_other_questions_are_refused(graph):
    found = answer("What is the fee?", None, graph=graph)
    assert found.refused and found.text == REFUSAL_TEXT


def test_a_graph_and_an_index_of_two_universities_are_refused(graph):
    with pytest.raises(ValueError, match="buet"):
        answer("Who heads CSE?", FakeIndex("buet"), graph=graph)


def test_the_command_line(path, capsys):
    assert main(["ask", "Who heads CSE?", "--graph", str(path)]) == 0
    shown = capsys.readouterr().out
    assert "Pranab Kumar Dhar" in shown and "https://cuet.ac.bd/department:cse" in shown
    with pytest.raises(SystemExit, match="--graph"):
        main(["ask", "Who heads CSE?"])
