"""Search by word and by meaning together, in two languages, with a model of our own."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
import yaml

from engine.contracts.documents import Chunk, CleanDocument, content_hash
from engine.contracts.evaluation import EvalCase
from engine.contracts.jsonio import write_jsonl
from engine.contracts.retrieval import RetrievedChunk
from engine.evaluation.runner import EvalConfig, score_case
from engine.knowledge import embedding, indexer, rag
from engine.knowledge.graph import Graph, Source
from engine.knowledge.graph_answers import GraphAnswers
from engine.knowledge.graph_boost import GraphBoost, with_boost
from engine.knowledge.indexer import IndexConfig, _embed, build_index
from engine.knowledge.rag import RagConfig, _look, _merge, answer
from engine.knowledge.retriever import DenseRetriever, HybridRetriever, load_retriever
from engine.knowledge.store import NumpyStore

CONFIGS = Path(__file__).parents[2] / "configs"
ENGLISH, BANGLA = "What is the admission fee?", "ভর্তি ফি কত?"
CHUNK = {
    "chunk_id": "c",
    "doc_id": "d",
    "text": "",
    "ordinal": 0,
    "canonical_url": "https://cuet.ac.bd",
    "university_id": "cuet",
}


def _hit(id: str, score: float, text: str = "") -> RetrievedChunk:
    return RetrievedChunk(id, id, text or id, score, university_id="cuet")


class Side:
    """One half of a hybrid index: what it finds for each question."""

    university_id, index_id = "cuet", "i1"

    def __init__(self, **found):
        self.found, self.asked = found, []

    def retrieve(self, question, top_k=5):
        self.asked.append((question, top_k))
        key = "bangla" if question == BANGLA else "english"
        return [_hit(*hit) for hit in self.found.get(key, [])][:top_k]


def _search(index, *wordings, **config):
    config = RagConfig(**{"top_k": 5, **config})
    return _merge(index, [_look(index, wording, config) for wording in wordings], config)


def test_each_kind_of_result_is_merged_with_its_like_before_they_are_fused():
    fee = "admission fee"
    words = Side(english=[("w", 9.0, fee), ("both", 8.0, fee)], bangla=[("bw", 50.0, BANGLA)])
    meaning = Side(english=[("both", 0.6), ("m", 0.5)], bangla=[("bm", 0.9), ("m", 0.7)])
    found, supported = _search(HybridRetriever(meaning, words, 20), ENGLISH, BANGLA)
    # by meaning: bm .9, m .7, both .6; by words: w and bw lead their own language, then both
    assert found == supported
    # Third in each list beats first in one. Fusing all four lists would put m second.
    assert [chunk.doc_id for chunk in found] == ["both", "bm", "w", "bw", "m"]
    assert {top_k for _, top_k in words.asked + meaning.asked} == {20}


def test_one_wording_finds_what_the_index_itself_does():
    words = Side(english=[("a", 9.0), ("b", 8.0)])
    index = HybridRetriever(Side(english=[("b", 0.6), ("c", 0.5)]), words)
    assert _search(index, ENGLISH)[0] == index.retrieve(ENGLISH, 5)
    assert index.index_id == "i1"


def test_the_word_rule_leaves_what_was_found_by_meaning():
    words = Side(english=[("thin", 9.0, "admission"), ("good", 1.0, "admission fee")])
    index = HybridRetriever(Side(english=[("other words", 0.7, "cost of joining")]), words)
    found, _ = _search(index, ENGLISH, min_coverage=1.0)
    assert {chunk.doc_id for chunk in found} == {"good", "other words"}


def test_an_index_by_meaning_alone_is_not_judged_by_shared_words():
    """The best passage in both languages, though it shares no word with either."""

    class Store:
        def search(self, vector, top_k, period=None):
            found = [("other", 0.4, "admission notice"), ("best", 0.8, "cost of joining")]
            return [
                (Chunk.from_dict({**CHUNK, "chunk_id": id, "text": text}), score)
                for id, score, text in found
            ]

    index = DenseRetriever(Store(), Letters(), university_id="cuet")
    found, supported = _search(index, ENGLISH, BANGLA)
    assert [chunk.chunk_id for chunk in found] == ["best", "other"] and supported == found


def test_only_the_word_half_is_boosted(tmp_path):
    graph = Graph("cuet")
    source = Source("https://cuet.ac.bd", "q", "2026-09-09")
    graph.add_entity("file:exam", "exam", source)
    graph.add_attribute("file:exam", "type", "exam", source)
    graph.save(tmp_path / "graph.sqlite")
    graph = GraphAnswers.open(tmp_path / "graph.sqlite")
    sides = [Side(english=[("page", 1.05), ("exam", 1.0)]) for _ in range(2)]
    index = with_boost(HybridRetriever(*sides, 30, 7), graph, 0.1)
    by_words, by_meaning = index.candidates("When is the exam?", 5)
    assert [chunk.doc_id for chunk in by_words] == ["exam", "page"]
    assert [chunk.doc_id for chunk in by_meaning] == ["page", "exam"]
    assert (index.candidate_k, index.rrf_k) == (30, 7)
    assert isinstance(with_boost(sides[1], graph, 0.1), GraphBoost)


def _config(**more):
    return RagConfig(provider="openai-compatible", model="m", translate=True, **more)


def test_the_question_is_searched_while_it_is_translated(monkeypatch):
    searched = threading.Event()

    class Index(Side):
        def retrieve(self, question, top_k=5):
            searched.set()
            return super().retrieve(question, top_k)

    def chat(system, *_, **__):
        if system == rag.TO_BANGLA_PROMPT:
            assert searched.wait(5), "the search waited for the translation"
            return BANGLA, {}
        return "100 [1]", {}

    monkeypatch.setattr(rag, "_chat", chat)
    index = Index(english=[("a", 1.0)], bangla=[("b", 1.0, BANGLA)])
    found = answer(ENGLISH, index, _config())
    assert [question for question, _ in index.asked] == [ENGLISH, BANGLA]
    assert found.text == "100 [1]" and set(found.retrieved_chunk_ids) == {"a", "b"}


@pytest.mark.parametrize("label", ["Bangla: ", "Bangla translation: ", "**বাংলা:** ", "অনুবাদ: "])
def test_a_label_before_the_bangla_is_not_searched_for(monkeypatch, label):
    for bangla in (BANGLA, "বাংলা বিভাগ: শিক্ষক কত জন?"):
        monkeypatch.setattr(rag, "_chat", lambda *_, bangla=bangla, **__: (label + bangla, {}))
        assert rag._in_other_language(ENGLISH, "m") == bangla


def test_a_connection_that_went_away_is_opened_again(monkeypatch):
    monkeypatch.setenv("LLM_URL", "https://llm.test/v1")
    calls = []

    def post(url, **_):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        body = {"choices": [{"message": {"content": "hi"}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(rag, "_http", lambda: SimpleNamespace(post=post))
    assert rag._chat("s", "u", "m", 0.0)[0] == "hi" and len(calls) == 2


def test_a_server_that_takes_too_long_is_not_asked_twice(monkeypatch):
    monkeypatch.setenv("LLM_URL", "https://llm.test/v1")
    calls = []

    def post(**_):
        calls.append(1)
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(rag, "_http", lambda: SimpleNamespace(post=post))
    with pytest.raises(RuntimeError, match="could not answer"):
        rag._chat("s", "u", "m", 0.0)
    assert len(calls) == 1


def test_evaluation_sees_what_both_halves_found(monkeypatch):
    def chat(system, *_, **__):
        return (BANGLA if system == rag.TO_BANGLA_PROMPT else "ফি [1]"), {}

    monkeypatch.setattr(rag, "_chat", chat)
    index = HybridRetriever(Side(bangla=[("m", 0.9)]), Side(english=[("w", 9.0, "admission fee")]))
    for relevant in "mw":
        case = EvalCase("1", ENGLISH, True, [relevant], ["ফি"])
        result = score_case(case, index, EvalConfig(rag=_config()))
        assert result.metrics["recall_at_k"] == 1.0, result.failure_reason


# ── building the index ─────────────────────────────────────────────────────


class Letters:
    """An embedder that counts letters, so like texts get like vectors."""

    dimensions, name = 26, "letters"

    def __init__(self, fail_after: int = 10**9):
        self.seen, self.fail_after = [], fail_after

    def embed(self, texts):
        if len(self.seen) + len(texts) > self.fail_after:
            raise RuntimeError("stopped")
        self.seen += texts
        rows = [[text.lower().count(chr(97 + i)) + 0.01 for i in range(26)] for text in texts]
        return embedding.normalise(np.array(rows, dtype=np.float32))


def _chunks(*texts):
    return [Chunk.from_dict({**CHUNK, "text": text, "title": f"T{text}"}) for text in texts]


def test_a_passage_added_after_a_search_is_found():
    store = NumpyStore()
    for id, vector in (("a", [1.0, 0.0]), ("b", [0.0, 1.0])):
        store.add([Chunk.from_dict({**CHUNK, "chunk_id": id})], np.array([vector]))
        assert store.search(np.array(vector), 1)[0][0].chunk_id == id


def test_only_text_not_seen_before_is_embedded(tmp_path):
    cache, first, second = tmp_path / "new" / "vectors.db", Letters(), Letters()
    before = _embed(_chunks("bbb", "a", "a"), first, False, cache)
    after = _embed(_chunks("a", "cc", "bbb"), second, False, cache)
    assert first.seen == ["a", "bbb"] and second.seen == ["cc"]
    assert np.array_equal(after[[2, 0]], before[:2])
    titled = Letters()
    _embed(_chunks("a"), titled, True, cache)
    assert titled.seen == ["Ta\na"]
    other = Letters()
    other.name = "another model"
    _embed(_chunks("a"), other, False, cache)
    assert other.seen == ["a"]


def test_a_stopped_run_goes_on_where_it_was(tmp_path, monkeypatch):
    monkeypatch.setattr(indexer, "_SAVE_EVERY", 1)
    with pytest.raises(RuntimeError, match="stopped"):
        _embed(_chunks("a", "bb", "ccc"), Letters(fail_after=2), False, tmp_path / "v.db")
    again = Letters()
    assert len(_embed(_chunks("a", "bb", "ccc"), again, False, tmp_path / "v.db")) == 3
    assert again.seen == ["ccc"]


def test_a_broken_vector_is_not_kept(tmp_path):
    broken = Letters()
    broken.embed = lambda texts: np.full((len(texts), 26), np.nan)
    with pytest.raises(ValueError, match="the embedder returned"):
        _embed(_chunks("a"), broken, False, tmp_path / "v.db")
    assert np.isfinite(_embed(_chunks("a"), Letters(), False, tmp_path / "v.db")).all()


def test_cuets_hybrid_index_is_built_and_opened_with_its_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("RETRIEVAL_MODE", raising=False)
    embedder = Letters()
    for module in ("indexer", "retriever"):
        monkeypatch.setattr(f"engine.knowledge.{module}.build_embedder", lambda **_: embedder)
    text = "There are 130 seats in computer science."
    docs = []
    for kind in ("html", "pdf", "word", "image"):
        url, said = f"https://cuet.ac.bd/{kind}", f"{text} ({kind})"
        docs.append(
            CleanDocument(
                kind, url, url, "Admission", said, content_hash(said), "2026-09-09", [], {}, "cuet"
            )
        )
        docs[-1].file_type, docs[-1].page_type = kind, "other"
    write_jsonl(tmp_path / "documents.jsonl", docs)
    settings = yaml.safe_load((CONFIGS / "index.cuet.hybrid.yaml").read_text())
    path = build_index(tmp_path / "documents.jsonl", tmp_path, IndexConfig.from_dict(settings))
    kinds = ["html", "pdf", "word"]  # an image has no text to rely on
    assert sorted(embedder.seen) == [f"Admission\n{text} ({kind})" for kind in kinds]
    index = load_retriever(path)
    assert isinstance(index, HybridRetriever) and index.candidate_k == 50
    assert index.sparse.english_search and index.index_id == path.name
    assert sorted(chunk.doc_id for chunk in index.retrieve("admission seats")) == kinds


def test_cuets_two_indexes_differ_only_in_the_files_and_the_search_by_meaning():
    plain, hybrid = (
        IndexConfig.from_dict(yaml.safe_load((CONFIGS / name).read_text()))
        for name in ("index.cuet.yaml", "index.cuet.hybrid.yaml")
    )
    for key in ("site", "english_search", "chunk"):
        assert getattr(plain, key) == getattr(hybrid, key)
    assert hybrid.file_types == [*plain.file_types, "pdf", "word"]


# ── the model on our own server ────────────────────────────────────────────


def test_the_model_must_have_been_fetched(tmp_path, monkeypatch):
    pytest.importorskip("onnxruntime")
    for folder in ("", str(tmp_path)):
        monkeypatch.setenv("BGE_M3_DIR", folder)
        with pytest.raises(ValueError, match="get_bge_m3.sh"):
            embedding.build_embedder("bge-m3")


def test_the_model_does_not_pass_for_another(tmp_path, monkeypatch):
    pytest.importorskip("onnxruntime")
    (tmp_path / "model.onnx").touch()
    monkeypatch.setenv("BGE_M3_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="runs only BAAI/bge-m3"):
        embedding.build_embedder("bge-m3", "embed-multilingual-v3.0")


def test_texts_are_cut_padded_and_returned_in_order(monkeypatch):
    model = object.__new__(embedding.BgeM3Embedder)
    model.batch_size, model.dimensions, model.MAX_TOKENS = 2, 2, 4
    batches = []

    def encode(texts):  # <s>, one token per letter, </s>
        return [SimpleNamespace(ids=[0, *(ord(c) for c in text), 2]) for text in texts]

    def run(_, inputs):
        batches.append({key: value.tolist() for key, value in inputs.items()})
        return [np.array([[row[1], 1.0] for row in inputs["input_ids"]], dtype=np.float32)]

    model._tokenizer = SimpleNamespace(encode_batch=encode)
    model._session = SimpleNamespace(run=run)
    vectors = model.embed(["zzzzz", "b", "cc"])
    assert np.allclose(vectors[:, 0] / vectors[:, 1], [ord("z"), ord("b"), ord("c")])
    assert batches[0]["input_ids"] == [[0, 98, 2, 1], [0, 99, 99, 2]]
    assert batches[0]["attention_mask"] == [[1, 1, 1, 0], [1, 1, 1, 1]]
    assert batches[1]["input_ids"] == [[0, 122, 122, 2]]


def test_the_local_model_is_loaded_once_for_the_whole_program(monkeypatch):
    made = []
    monkeypatch.setattr(embedding, "BgeM3Embedder", lambda model: made.append(model) or object())
    embedding._bge_m3.cache_clear()
    try:
        first = embedding.build_embedder("bge-m3")
        assert embedding.build_embedder("bge-m3", "BAAI/bge-m3") is first and len(made) == 1
    finally:
        embedding._bge_m3.cache_clear()
