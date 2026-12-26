"""A question finds the files it describes, in Bangla too, and loses none of the others."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from engine.contracts.evaluation import EvalCase
from engine.contracts.retrieval import RetrievedChunk
from engine.evaluation.runner import EvalConfig, score_case
from engine.knowledge import rag
from engine.knowledge.file_labels import types_asked, years_in
from engine.knowledge.graph import Graph, Source
from engine.knowledge.graph_answers import GraphAnswers
from engine.knowledge.graph_boost import POOL, GraphBoost
from engine.knowledge.rag import RagConfig, _look, _merge, answer
from engine.knowledge.words import asked_terms, is_bangla, stem, words

SOURCE = Source("https://cuet.ac.bd", "q", "2026-09-09")


@pytest.fixture
def graph(tmp_path):
    graph = Graph("cuet")
    for id, name in {
        "department:EEE": "Electrical and Electronic Engineering",
        "department:cse": "Computer Science & Engineering",
        "institute:IICT": "Institute of Information and Communication Technology",
    }.items():
        graph.add_entity(id, name, SOURCE)
        graph.add_attribute(id, "code", id.split(":")[1], SOURCE)
    graph.add_entity("office:registrar", "Registrar", SOURCE)
    for doc, type, date, about, posted in (
        ("eee", "exam", "2026-01-02", "department:EEE", "institute:IICT"),
        ("ict", "exam", "2025-01-02", None, "institute:IICT"),
        ("reg", "job", "2026-01-02", None, "office:registrar"),
        ("bare", None, None, None, None),
    ):
        file = f"file:{doc}"
        graph.add_entity(file, doc, SOURCE)
        for key, value in (("type", type), ("date", date)):
            if value:
                graph.add_attribute(file, key, value, SOURCE)
        for relation, unit in (("ABOUT", about), ("ISSUED_BY", posted)):
            if unit:
                graph.relate(file, relation, unit, SOURCE)
    graph.save(tmp_path / "graph.sqlite")
    return GraphAnswers.open(tmp_path / "graph.sqlite")


class Index:
    university_id = "cuet"
    index_id = "i1"

    def __init__(self, **scores):
        self.scores, self.asked, self.doc_ids = scores, [], set(scores)

    def retrieve(self, question, top_k=5):
        self.asked.append((question, top_k))
        return [
            RetrievedChunk(f"{id}#0", id, f"text of {id}", score, university_id="cuet")
            for id, score in sorted(self.scores.items(), key=lambda pair: -pair[1])
        ][:top_k]


def _found(graph, question, top_k=5, **scores):
    hits = GraphBoost(Index(**scores), graph, 0.1).retrieve(question, top_k)
    return {hit.doc_id: round(hit.score, 3) for hit in hits}


def test_each_thing_in_common_moves_a_file_up(graph):
    found = _found(graph, "When is the eee exam in 2026?", page=1.3, eee=1.0, ict=1.0, reg=1.0)
    assert found == {"eee": 1.331, "page": 1.3, "ict": 1.1, "reg": 1.1}
    assert list(found) == ["eee", "page", "ict", "reg"]


def test_who_posted_a_file_counts_only_when_its_title_names_nobody(graph):
    found = _found(graph, "Anything from IICT?", eee=1.0, ict=1.0)
    assert found == {"ict": 1.1, "eee": 1.0}


def test_it_prefers_and_never_filters(graph):
    found = _found(graph, "EEE exam", bare=5.0, unknown=4.0, eee=1.0)
    assert list(found) == ["bare", "unknown", "eee"]


def test_a_year_in_the_title_counts_when_the_site_gives_no_date(graph):
    graph.name["file:bare"] = "Professor List of CUET-2026"
    assert _found(graph, "Professors in 2026", bare=1.0) == {"bare": 1.1}


def test_a_file_below_the_cut_can_still_come_up(graph):
    assert list(_found(graph, "EEE exam", top_k=1, page=1.1, eee=1.0)) == ["eee"]


def test_a_question_about_no_file_is_searched_as_before(graph):
    index = Index(eee=1.0)
    boost = GraphBoost(index, graph, 0.1)
    assert [hit.score for hit in boost.retrieve("Where is CUET?", 3)] == [1.0]
    boost.retrieve("EEE exam", 3)
    assert [top_k for _, top_k in index.asked] == [3, POOL]
    assert boost.retrieve("EEE exam", 0) == []
    assert boost.index_id == "i1"


def test_two_universities_are_refused(graph):
    index = Index()
    index.university_id = "buet"
    with pytest.raises(ValueError, match="buet"):
        GraphBoost(index, graph, 0.1)


@pytest.mark.parametrize(
    ("question", "types"),
    [
        ("How long will the research assistant job last?", {"job"}),
        ("Who can apply for the M.Sc. programme?", {"admission", "admission_list"}),
        ("When does the EEE exam start?", {"exam"}),
        ("Where is the administration building?", set()),
        ("When does the last bus leave?", set()),
        ("How do I report ragging?", set()),
    ],
)
def test_types_a_question_is_about(question, types):
    assert types_asked(question) == types


def test_years_in_either_script():
    assert years_in("২০২৪ সালের") == {"2024"}
    assert years_in("২০২৫-২৬ সেশনে") == years_in("session 2025–2026") == {"2025", "2026"}
    assert years_in("published 2026-01-22, call 01720251234") == {"2026"}


def test_bangla_words_stay_whole():
    assert words("ভর্তি ফি কত?") == ["ভর্তি", "ফি", "কত"]
    assert words("২০২৫-২৬ সেশনে।") == ["2025", "26", "সেশনে"]
    assert words("নি\u09dfোগ") == words("নিয়োগ".replace("\u09df", "\u09af\u09bc"))
    assert words("র\u200d্যাগিং") == words("র্যাগিং")
    assert words("CUET's Fee_2") == ["cuet", "s", "fee_2"]
    assert words("ফি ৳500 হবে৷") == ["ফি", "500", "হবে"]


def test_bangla_is_known_in_either_script():
    assert is_bangla("CUET-এ ফি") and is_bangla("vorti fee koto lagbe?")
    assert is_bangla("exam fee koto") and is_bangla("CUET er VC ke")
    assert not is_bangla("fee ২০২৫") and not is_bangla("Who is Dr. Chai?")
    assert not is_bangla("When is the ASE exam and who runs ASE?")


def test_bangla_endings_and_question_words_do_not_count():
    assert len({stem(word) for word in ("হল", "হলের", "হলে")}) == 1
    assert len({stem(word) for word in ("নম্বর", "নম্বরের")}) == 1
    assert asked_terms("চুয়েটে ভর্তির ফি কত?", "cuet") == ["ভর্তি", "ফি"]
    assert asked_terms("CUET-র CSEতে ৫টি হল", "cuet") == ["cse", "5", "হল"]


def test_a_short_word_or_a_name_is_not_taken_for_an_ending():
    assert len({stem(word) for word in ("কোটা", "কোটি", "ফি", "ফিরে", "হার", "হাতে")}) == 6
    assert stem("পরীক্ষায়") == stem("পরীক্ষা") and stem("সময়") == words("সময়")[0]
    assert asked_terms("১০টায় ২য় কোনটা?", "cuet") == ["10", "2"]
    assert stem("রাতে") == stem("রাত") and stem("বছরের") == stem("বছর")
    assert asked_terms("আমির কোন বিভাগে?", "cuet") == [stem("আমির"), "বিভাগ"]
    assert asked_terms("আব্দুল কাদের কে?", "cuet") == ["আব্দুল", stem("কাদের")]


QUESTION = "ভর্তি ফি কত?"


@pytest.fixture
def model(monkeypatch):
    """A model that translates as told, then answers citing [1]. Records its requests."""
    monkeypatch.setenv("LLM_URL", "https://llm.test/v1")

    def use(translation: str, status: int = 200):
        sent = []

        def post(url, **kwargs):
            system, user = (m["content"] for m in kwargs["json"]["messages"])
            translating = system.startswith("Translate")
            assert translating or system == rag.STRICT_PROMPT
            sent.append((translating, user))
            reply = translation if translating else "একশ টাকা [1]"
            body = {"choices": [{"message": {"content": reply}, "finish_reason": "stop"}]}
            return httpx.Response(
                status if translating else 200, json=body, request=httpx.Request("POST", url)
            )

        monkeypatch.setattr(rag, "_http", lambda: SimpleNamespace(post=post))
        return sent

    return use


class English(Index):
    def retrieve(self, question, top_k=5):
        self.asked.append(question)
        return [RetrievedChunk("c", "d", "The admission fee is 100.", 1.0, university_id="cuet")]


def _search(retriever, wordings, config):
    return _merge(retriever, [_look(retriever, one, config) for one in wordings], config)


def _config(**more):
    return RagConfig(provider="openai-compatible", model="m", min_coverage=0.5, **more)


def test_a_bangla_question_is_searched_in_both_and_answered_as_asked(model):
    sent, index = model("What is the admission fee?"), English()
    found = answer(QUESTION, index, _config(translate=True))
    assert found.text == "একশ টাকা [1]" and found.question == QUESTION
    assert index.asked == [QUESTION, "What is the admission fee?"]
    assert [translating for translating, _ in sent] == [True, False]
    assert sent[1][1].endswith(f"Question:\n{QUESTION}")


def test_neither_wording_drowns_the_other():
    """A long Bangla question scores higher on everything than its short translation."""
    texts = {"a": "ছাত্র", "b": "ছাত্র", "c": "ভর্তি ফি", "d": "admission fee"}

    class Two:
        def retrieve(self, question, top_k=5):
            english = {"d": 9.0, "a": 1.0}
            scores = english if question == "admission fee" else {"a": 90.0, "b": 80.0, "c": 70.0}
            return [RetrievedChunk(id, id, texts[id], score) for id, score in scores.items()]

    readings = ["ছাত্র ভর্তি ফি কত", "admission fee"]
    found, supported = _search(Two(), readings, RagConfig(top_k=2, min_coverage=0.5))
    assert [chunk.doc_id for chunk in found] == ["d", "c"]
    assert [chunk.doc_id for chunk in supported] == ["d", "c"]


def test_without_translation_the_english_passage_is_not_enough(model):
    model("unused")
    assert answer(QUESTION, English(), _config()).refused


def test_an_english_question_is_searched_in_bangla_too(model):
    sent, index = model(QUESTION), English()
    found = answer("What is the admission fee?", index, _config(translate=True))
    assert index.asked == ["What is the admission fee?", QUESTION] and not found.refused
    assert sent[-1][1].endswith("Question:\nWhat is the admission fee?")


def test_a_reply_without_bangla_is_not_searched_for_as_bangla(model):
    model("What is the admission fee, please?")
    index = English()
    assert not answer("What is the admission fee?", index, _config(translate=True)).refused
    assert index.asked == ["What is the admission fee?"]


def test_without_translation_there_is_no_extra_call(model):
    sent = model("unused")
    answer("What is the admission fee?", English(), _config())
    assert [translating for translating, _ in sent] == [False]


def test_a_label_before_the_translation_is_not_searched_for(model):
    model('Fees?</think>Here is the translation: "What is the admission fee?"')
    index = English()
    answer(QUESTION, index, _config(translate=True))
    assert index.asked[1] == "What is the admission fee?"


@pytest.mark.parametrize(
    "question",
    [
        "Will the question paper be given at 9:30 AM?",
        "What is the question pattern: MCQ or written?",
        "Where are the previous question papers: CSE or EEE?",
        "The user manual: where can I download it?",
    ],
)
def test_a_colon_in_the_question_is_not_a_label(model, question):
    labels = ("", "English: ", "**Translation:** ", "**English translation**: ")
    labels += ("The translated question is: ", "The user is asking: ", "Translate: ")
    labels += ("Translate the user's question into plain English.\n\n",)
    for reply in (label + question for label in labels):
        model(reply)
        index = English()
        answer(QUESTION, index, _config(translate=True))
        assert index.asked[1] == question


def test_what_the_answer_was_written_from_is_reported_first():
    class Two:
        def retrieve(self, question, top_k=5):
            if question == "admission fee":
                return [
                    RetrievedChunk("top", "top", "hall", 9.0),
                    RetrievedChunk("good", "good", "admission fee", 2.0),
                ]
            return [RetrievedChunk(id, id, "ভর্তি", 5.0) for id in ("x0", "x1")]

    config = RagConfig(top_k=2, min_coverage=0.5)
    found, supported = _search(Two(), ["ছাত্র ভর্তি আবেদন", "admission fee"], config)
    assert [c.doc_id for c in supported] == ["good"] and found[0].doc_id == "good"


def test_a_graph_without_files_says_the_boost_is_off(graph, caplog):
    graph.kind = {id: kind for id, kind in graph.kind.items() if kind != "file"}
    GraphBoost(Index(), graph, 0.1)
    assert "does nothing" in caplog.text


def test_an_index_without_the_graphs_files_says_the_boost_is_off(graph, caplog):
    GraphBoost(Index(eee=1.0), graph, 0.1)
    assert not caplog.text
    GraphBoost(Index(page=1.0), graph, 0.1)
    assert "does nothing" in caplog.text


def test_a_reply_that_is_no_answer_is_a_failed_translation(monkeypatch):
    monkeypatch.setenv("LLM_URL", "https://llm.test/v1")
    odd = [{"error": "busy"}, {"choices": []}]
    odd += [{"choices": [{"message": message}]} for message in (None, "hi", {"content": [1]})]
    for reply in [{"text": "<html>"}, *({"json": payload} for payload in odd)]:
        response = httpx.Response(200, request=httpx.Request("POST", "https://llm.test"), **reply)
        server = SimpleNamespace(post=lambda response=response, **_: response)
        monkeypatch.setattr(rag, "_http", lambda server=server: server)
        assert answer(QUESTION, English(), _config(translate=True)).refused


def test_evaluation_scores_what_either_search_found(model):
    model("What is the admission fee?")

    class Two(Index):
        def retrieve(self, question, top_k=5):
            id, text = ("bn", QUESTION) if question == QUESTION else ("en", question)
            return [RetrievedChunk(id, id, text, 1.0, university_id="cuet")]

    for relevant in ("bn", "en"):
        case = EvalCase("1", QUESTION, True, [relevant], ["টাকা"])
        result = score_case(case, Two(), EvalConfig(rag=_config(translate=True)))
        assert result.metrics["recall_at_k"] == 1.0, result.failure_reason


def test_a_failed_translation_leaves_the_question_as_it_was(model):
    model("x", status=500)
    index = English()
    assert answer(QUESTION, index, _config(translate=True)).refused
    assert index.asked == [QUESTION]
