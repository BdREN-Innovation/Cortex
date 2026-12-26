"""A keyword-only index: built without keys, searched by word, refused when thin."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from engine.contracts.documents import CleanDocument, content_hash
from engine.contracts.jsonio import write_jsonl
from engine.contracts.retrieval import RetrievedChunk
from engine.knowledge import rag
from engine.knowledge.indexer import IndexConfig, build_index
from engine.knowledge.rag import REFUSAL_TEXT, RagConfig, answer, coverage
from engine.knowledge.retriever import load_retriever


def _doc(id: str, title: str, text: str, file_type: str = "html") -> CleanDocument:
    url = f"https://cuet.ac.bd/{id}"
    return CleanDocument(
        doc_id=id,
        source_url=url,
        canonical_url=url,
        title=title,
        text=text,
        content_hash=content_hash(text),
        fetched_at="2026-09-09",
        section_path=[],
        meta={},
        university_id="cuet",
        file_type=file_type,
        page_type="other",
    )


@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.delenv("RETRIEVAL_MODE", raising=False)
    path = tmp_path / "documents.jsonl"
    write_jsonl(
        path,
        [
            _doc("career", "Career Club", "It was founded in 2017 by students."),
            _doc("seats", "Admission", "There are 130 seats in computer science."),
            _doc("order", "Leave order", "Career leave granted to travel to Japan.", "pdf"),
        ],
    )
    config = IndexConfig.from_dict(
        {
            "site": "cuet",
            "retrieval_mode": "sparse",
            "english_search": True,
            "file_types": ["html"],
            "embedding_provider": "cohere",
        }
    )
    return build_index(path, tmp_path, config)


def test_it_needs_no_embedder_and_holds_only_the_chosen_file_types(index):
    retriever = load_retriever(index)
    assert {c.doc_id for c in retriever.retrieve("career seats leave Japan", 10)} == {
        "career",
        "seats",
    }
    assert not (index / "vectors.npy").exists()


def test_titles_and_plurals_are_searched(index):
    retriever = load_retriever(index)
    assert retriever.retrieve("What is the career clubs?")[0].doc_id == "career"
    assert retriever.retrieve("What is the?") == []


def test_it_refuses_to_pretend_it_has_vectors(index, monkeypatch):
    monkeypatch.setenv("RETRIEVAL_MODE", "hybrid")
    with pytest.raises(ValueError, match="keyword search only"):
        load_retriever(index)


def test_new_settings_leave_existing_index_ids_alone(tmp_path):
    from engine.knowledge.indexer import _default_index_id

    plain = _default_index_id(IndexConfig(site="x"), tmp_path)
    assert _default_index_id(IndexConfig(site="x", file_types=[]), tmp_path) == plain
    assert _default_index_id(IndexConfig(site="x", file_types=["pdf"]), tmp_path) != plain


def _chunk(id: str, text: str, score: float = 1.0) -> RetrievedChunk:
    return RetrievedChunk(id, id, text, score, university_id="cuet")


def test_coverage_counts_only_the_words_that_matter():
    chunk = _chunk("a", "130 seats in science")
    assert coverage("How many seats does CUET have in science?", chunk) == 1.0
    assert coverage("What is the seat rent?", chunk) == 0.5
    assert coverage("What is it?", chunk) == 0.0


class Fixed:
    def __init__(self, *chunks):
        self.chunks = list(chunks)

    def retrieve(self, question, top_k=5):
        return self.chunks


def test_a_passage_about_too_little_of_the_question_is_not_used():
    found = answer(
        "library opening hours", Fixed(_chunk("a", "library", 99.0)), RagConfig(min_coverage=0.5)
    )
    assert found.refused


@pytest.fixture
def ask(monkeypatch):
    """Ask with a model that replies as told; returns the answer and its request."""
    monkeypatch.setenv("LLM_URL", "https://llm.test/v1/")
    monkeypatch.setenv("LLM_API_KEY", "secret")

    def run(reply: str, finish: str = "stop"):
        sent = {}

        def post(url, **kwargs):
            sent.update(url=url, **kwargs)
            body = {"choices": [{"message": {"content": reply}, "finish_reason": finish}]}
            return httpx.Response(200, json=body, request=httpx.Request("POST", url))

        monkeypatch.setattr(rag, "_http", lambda: SimpleNamespace(post=post))
        chunks = [_chunk(id, f"seats {id}") for id in ("a", "b", "c")]
        config = RagConfig(provider="openai-compatible", model="m")
        return answer("seats", Fixed(*chunks), config), sent

    return run


def test_only_cited_passages_are_listed_and_numbers_follow_them(ask):
    found, sent = ask("Thirty [3, 1]. More [3][9].")
    assert found.text == "Thirty [1][2]. More [1]."
    assert [c.doc_id for c in found.citations] == ["c", "a"]
    assert sent["url"] == "https://llm.test/v1/chat/completions"
    assert sent["headers"]["Authorization"] == "Bearer secret"


@pytest.mark.parametrize(
    "reply",
    ["Thirty.", "Thirty [9].", "", "[1]", "[1][2]\n", REFUSAL_TEXT, f"{REFUSAL_TEXT} But see [1]."],
)
def test_an_answer_without_a_source_is_a_refusal(ask, reply):
    found, _ = ask(reply)
    assert found.refused and found.text == REFUSAL_TEXT and found.citations == []


def test_a_cut_off_answer_is_an_error(ask):
    with pytest.raises(RuntimeError, match="ran out of room"):
        ask("Thirty [1]", finish="length")


def test_the_provider_needs_its_address(monkeypatch):
    monkeypatch.delenv("LLM_URL", raising=False)
    with pytest.raises(ValueError, match="LLM_URL"):
        rag._openai_compatible_generate("q", "c", "m", 0.0)


def test_ask_reads_the_rag_settings_of_an_eval_config(index, tmp_path, monkeypatch, capsys):
    from engine.cli.main import main

    config = tmp_path / "eval.yaml"
    config.write_text("top_k: 9\nrag:\n  min_coverage: 1.0\n")
    question = "Where is the career canteen?"
    assert main(["ask", question, "--index", str(index)]) == 0
    assert REFUSAL_TEXT not in capsys.readouterr().out
    assert main(["ask", question, "--index", str(index), "--config", str(config)]) == 0
    assert REFUSAL_TEXT in capsys.readouterr().out


def test_without_a_config_ask_refuses_what_the_index_does_not_know(index, capsys):
    from engine.cli.main import main

    assert main(["ask", "Which career suits a marine biologist?", "--index", str(index)]) == 0
    shown = capsys.readouterr()
    assert REFUSAL_TEXT in shown.out and "No model is used" in shown.err


def test_a_model_server_without_a_key_gets_no_empty_header(ask, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "")
    _, sent = ask("Thirty [1].")
    assert "Authorization" not in sent["headers"]


def test_a_refusal_with_a_remark_is_a_refusal_for_every_model(monkeypatch):
    monkeypatch.setattr(rag, "_gemini_generate", lambda **_: (f"{REFUSAL_TEXT} But see [1].", {}))
    chunks = Fixed(_chunk("a", "seats"))
    assert answer("seats", chunks, RagConfig(provider="gemini", model="m")).refused


def test_eval_says_when_the_model_was_down(index, tmp_path, monkeypatch, capsys):
    from engine.cli.main import main

    monkeypatch.delenv("LLM_URL", raising=False)
    config = tmp_path / "eval.yaml"
    config.write_text("rag:\n  provider: openai-compatible\n  model: m\n")
    dataset = tmp_path / "golden.yaml"
    dataset.write_text(
        'cases:\n  - {case_id: a, question: "How many seats are there?", answerable: false}\n'
    )
    args = ["--dataset", str(dataset), "--index", str(index), "--config", str(config)]
    assert main(["--data-root", str(tmp_path), "eval", *args]) == 2
    shown = capsys.readouterr()
    assert "LLM_URL" in shown.err
    assert "hallucination_rate           0.000" in shown.out
    report = next((tmp_path / "runs").rglob("report.md")).read_text()
    assert "These numbers are not valid" in report


def test_a_missing_cohere_key_is_named(monkeypatch):
    from engine.knowledge.embedding import CohereEmbedder

    monkeypatch.setenv("COHERE_API_KEY", "")
    monkeypatch.delenv("CO_API_KEY", raising=False)
    with pytest.raises(ValueError, match="COHERE_API_KEY"):
        CohereEmbedder()
