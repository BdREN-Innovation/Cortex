"""Whether a department exists is settled by the university's own list."""

from __future__ import annotations

import pytest

from engine.contracts.retrieval import RetrievedChunk
from engine.knowledge import rag
from engine.knowledge.graph import Graph, Source
from engine.knowledge.graph_answers import GraphAnswers
from engine.knowledge.rag import RagConfig, answer
from engine.knowledge.unit_exists import unit_exists

UNITS = {
    "department:ME": "Mechanical Engineering",
    "department:EEE": "Electrical and Electronic Engineering",
    "department:cse": "Computer Science & Engineering",
    "department:Chemistry": "Department of Chemistry",
    "department:mme": "Materials and Metallurgical Engineering",
    "department:ETE": "Electronics & Telecommunication Engineering",
    "department:PME": "Petroleum And Mining Engineering",
    "department:MIE": "Mechatronics & Industrial Engineering",
    "institute:IICT": "Institute of Information and Communication Technology",
    "faculty:sci": "Science & Technology",
    "office:library": "Library",
    "office:incubator": "IT Business Incubator",
    "office:welfare": "Directorate Of Student's Welfare",
    "office:exam": "Controller of Examinations",
    "office:eng": "Engineering Office",
    "office:research": "Directorate of Research and Extension",
    "office:buy": "Procurement Section",
}


@pytest.fixture
def graph(tmp_path):
    graph = Graph("cuet")

    def said(quote: str) -> Source:
        return Source(f"https://cuet.ac.bd/{quote}", quote, "2026-09-09T18:07:21Z")

    name = "Chittagong University of Engineering & Technology"
    graph.add_entity("university:cuet", name, said("CUET"))
    for id, name in UNITS.items():
        graph.add_entity(id, name, said(name))
        if not id.startswith(("office", "faculty")):
            graph.add_attribute(id, "code", id.split(":")[1], said(id))
    graph.save(tmp_path / "graph.sqlite")
    return GraphAnswers.open(tmp_path / "graph.sqlite")


@pytest.mark.parametrize(
    "question, name",
    [
        ("Does CUET have a mechanical engineering department?", "Mechanical Engineering"),
        ("Is there an me department at CUET?", "Mechanical Engineering"),
        ("Is there an EEE dept.?", "Electrical and Electronic Engineering"),
        ("Does CUET have an Electrical and Electronics Engineering department?", "Electrical and"),
        ("Do you have a department of chemistry?", "Department of Chemistry"),
        ("Tell me if there is a computer science department at CUET", "Computer Science &"),
        ("Is there a science faculty at CUET?", "Science & Technology"),
        ("Does CUET have a Mechanical Engineering (ME) department?", "Mechanical Engineering"),
        ("Is there a department of EEE (Electrical and Electronic Engineering)?", "Electrical"),
        ("Is there an E.E.E. department?", "Electrical and Electronic Engineering"),
        ("Does CUET have an IT institute?", "Institute of Information and Communication"),
        ("Is there a mechanical engg department?", "Mechanical Engineering"),
        ("Is there a mechanical enginering department?", "Mechanical Engineering"),
        ("Is there an electronics and communication engineering department?", "Electronics & Tele"),
        ("Is there a mining and petroleum engineering department?", "Petroleum And Mining"),
        ("Is there a procurement office?", "Procurement Section"),
    ],
)
def test_a_listed_unit_is_a_yes(graph, question, name):
    found = unit_exists(graph, question)
    assert found.text.startswith(f"Yes. CUET's website lists {name}")
    assert len(found.citations) == 1 and name in found.citations[0].quote


@pytest.mark.parametrize(
    "question",
    [
        "Does CUET have a law department?",
        "Is there a Department of Law at Chittagong University of Engineering and Technology?",
        "Is law a department of CUET?",
        "Is a law department available at CUET?",
        "I want to know whether CUET has a law department",
    ],
)
def test_an_unlisted_department_is_a_no_with_the_whole_list(graph, question):
    found = unit_exists(graph, question)
    assert found.text.startswith(
        "No. CUET's website lists 8 departments, and Law is not one of them."
    )
    assert len(found.citations) == 8
    assert found.text.endswith("As of 9 September 2026, when the website was read.")


@pytest.mark.parametrize(
    "question, said",
    [
        ("Does CUET have a library department?", "Library is an office at CUET, not one of the 8"),
        ("Is there an exam department?", "Controller of Examinations is an office"),
        ("Does CUET have an IT department?", "Institute of Information and Communication"),
        ("Is there an ICT department?", "Institute of Information and Communication Technology is"),
        ("Is there a CSE institute?", "Computer Science & Engineering is a department at CUET"),
    ],
)
def test_a_unit_of_another_kind_is_called_what_it_is(graph, question, said):
    assert unit_exists(graph, question).text.startswith(said)


def test_a_name_close_to_a_real_one_is_not_just_denied(graph):
    for name, real in {
        "materials science": "Materials and Metallurgical Engineering",
        "mechnical engineering": "Mechanical Engineering",
        "chemisty": "Department of Chemistry",
        "CS": "Computer Science & Engineering",
        "metallurgy": "Materials and Metallurgical Engineering",
        "mining engineering": "Petroleum And Mining Engineering",
    }.items():
        text = unit_exists(graph, f"Is there a {name} department?").text
        assert "called exactly" in text and f"The closest: {real} (department)" in text
        assert not text.startswith("No.") and "is not one of them" not in text


def test_a_short_form_of_two_departments_names_both(graph):
    for name in ("mech", "electronics"):
        text = unit_exists(graph, f"Is there a {name} department?").text
        assert text.count("(department)") == 2


def test_a_missing_subject_beside_a_real_word_is_denied_with_the_real_name(graph):
    text = unit_exists(graph, "Is there an industrial and production engineering department?").text
    assert "is not one of them" in text and "Similar names: Mechatronics & Industrial" in text


def test_a_subject_whose_name_ends_like_another_is_not_that_one(graph):
    text = unit_exists(graph, "Does CUET have a biochemistry department?").text
    assert text.startswith("No.") and "Biochemistry is not one of them" in text


def test_a_faculty_asked_for_in_bangla_is_not_a_teacher(graph):
    english = "Does CUET have a law faculty?"
    assert unit_exists(graph, english) is None
    assert unit_exists(graph, english, asked_as="চুয়েটে কি আইন অনুষদ আছে?", bangla=True)


def test_each_of_two_names_is_answered(graph):
    text = unit_exists(graph, "Does CUET have CSE and law departments?").text
    assert "Yes. CUET's website lists Computer Science" in text and "and Law is not" in text


@pytest.mark.parametrize(
    "question",
    [
        "Is there a law office?",  # the site has no full list of offices
        "Is there a research center at CUET?",
        "Does CUET have an engineering department?",
        "Does CUET have an institute of research?",
        "Is there a seat in the CSE department?",
        "Is there a head of the law department?",
        "Does CUET have any female faculty?",
        "Does BUET have a law department?",
        "Is there a law department in BUET?",
        "Is there a new department at CUET?",
        "Did CUET have a law department in 2010?",
        "Does CUET have a good CSE department?",
        "Does CUET offer a law degree?",
        "Is there a CSE department notice?",
        "Does CUET have 18 departments?",
        "Does CUET have a strong CSE department?",
        "Do you have the department of CSE website?",
        "Is there a canteen beside CSE department?",
        "Is there a department for me?",
        "Does CUET have a faculty named Rahman?",
        "Does CUET have a guest faculty?",
        "Is the library section available today?",
        "Is there an exam center at CUET?",
        "Does CUET have a পুরকৌশল department?",
        "Is there a fire department?",
        "Is there a biochemistry institute of the department?",
        "Is there an ECE department?",
        "Is there a statistics faculty at CUET?",
        "Is there any information of the EEE department?",
        "Is it a department of CUET?",
        "IS IT A DEPARTMENT?",
        "Is there a student branch at CUET?",
    ],
)
def test_other_questions_are_left_to_the_documents(graph, question):
    assert unit_exists(graph, question) is None


def test_a_graph_that_lists_no_departments_does_not_deny_any(graph):
    for id in [id for id, kind in graph.kind.items() if kind == "department"]:
        del graph.kind[id], graph.unit_words[id], graph.name[id]
    assert unit_exists(graph, "Is there a law department?") is None


class Branch:
    """An index in which an office is all there is to find."""

    university_id = "cuet"

    def retrieve(self, question, top_k=5):
        return [RetrievedChunk("a", "a", "আইন/এস্টেট শাখা Law/Estate Branch", 1.0)]


def test_a_branch_translated_as_a_department_is_not_denied(graph):
    english = "Does CUET have a law department?"
    for branch in ("চুয়েটে কি আইন শাখা আছে?", "আইন কার্যাল\u09df আছে?", "law shakha ache ki?"):
        assert unit_exists(graph, english, asked_as=branch, bangla=True) is None
    assert unit_exists(graph, english, asked_as="চুয়েটে কি আইন বিভাগ আছে?", bangla=True)


def test_a_bangla_question_is_answered_from_the_list_in_bangla(graph, monkeypatch):
    asked = []

    def chat(system, *_, **__):
        asked.append(system)
        return "Does CUET have a law department?", {}

    monkeypatch.setattr(rag, "_chat", chat)
    config = RagConfig(provider="openai-compatible", model="m", translate=True)
    question = "চুয়েটে কি আইন বিভাগ আছে?"
    found = answer(question, Branch(), config, graph=graph)
    assert found.provider == "graph" and found.question == question
    assert found.text.startswith("না। CUET-এর ওয়েবসাইটে ৮টি বিভাগের তালিকা আছে, Law তার মধ্যে নেই।")
    assert found.text.endswith("ওয়েবসাইটটি ৯ সেপ্টেম্বর ২০২৬ তারিখে পড়া হয়েছে।")
    assert asked == [rag.TRANSLATE_PROMPT]
