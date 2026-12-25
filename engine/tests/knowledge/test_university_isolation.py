"""A retriever for one university must never return another university's text."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import yaml

from engine.contracts.documents import Chunk, CleanDocument, content_hash
from engine.contracts.jsonio import read_jsonl, write_jsonl
from engine.knowledge import indexer, retriever
from engine.knowledge.indexer import IndexConfig, build_index
from engine.knowledge.retriever import (
    DenseRetriever,
    HybridRetriever,
    SparseRetriever,
    load_retriever,
)
from engine.knowledge.store import NumpyStore

CONFIGS = Path(__file__).resolve().parents[2] / "configs"
QUESTION = "who heads the department"


class FakeEmbedder:
    name = "fake"
    dimensions = 2

    def embed(self, texts):
        return np.array([[1.0, 0.0]] * len(texts), dtype=np.float32)


def _chunk(chunk_id: str, university_id: str) -> Chunk:
    return Chunk(
        chunk_id=chunk_id,
        doc_id=chunk_id,
        text=f"{QUESTION} {chunk_id}",
        ordinal=0,
        canonical_url=f"https://{university_id or 'unknown'}.test/{chunk_id}",
        university_id=university_id,
    )


def _dense(chunks: list[Chunk], university_id: str = "cuet") -> DenseRetriever:
    store = NumpyStore()
    store.add(chunks, FakeEmbedder().embed(chunks))
    return DenseRetriever(store, FakeEmbedder(), university_id=university_id)


def _sparse(chunks: list[Chunk], university_id: str = "cuet") -> SparseRetriever:
    return SparseRetriever(chunks, university_id=university_id)


def _hybrid(chunks: list[Chunk]) -> HybridRetriever:
    return HybridRetriever(_dense(chunks), _sparse(chunks))


@pytest.fixture
def fake_embedder(monkeypatch):
    for module in (indexer, retriever):
        monkeypatch.setattr(module, "build_embedder", lambda **_: FakeEmbedder())
    monkeypatch.delenv("RETRIEVAL_MODE", raising=False)
    monkeypatch.delenv("RETRIEVAL_CORPUS_PATH", raising=False)


def _build(tmp_path: Path, site: str) -> Path:
    text = f"{QUESTION} at {site}. " * 40
    url = f"https://{site}.test/"
    doc = CleanDocument(site, url, url, site, text, content_hash(text), "2026-12-24")
    path = tmp_path / f"{site}.jsonl"
    write_jsonl(path, [doc])
    return build_index(path, out_root=tmp_path, config=IndexConfig(site=site))


@pytest.mark.parametrize("make", [_dense, _sparse, _hybrid])
def test_other_universities_are_rejected(make, caplog):
    hits = make([_chunk("a", "cuet"), _chunk("b", "bubt")]).retrieve(QUESTION)
    assert [(h.chunk_id, h.university_id) for h in hits] == [("a", "cuet")]
    assert "bubt" in caplog.text


@pytest.mark.parametrize("make", [_dense, _sparse, _hybrid])
def test_unlabelled_chunks_fail_loudly(make):
    with pytest.raises(ValueError, match="rebuild it"):
        make([_chunk("a", "")]).retrieve(QUESTION)


def test_hybrid_refuses_two_universities():
    with pytest.raises(ValueError, match="bubt"):
        HybridRetriever(_dense([_chunk("a", "cuet")]), _sparse([_chunk("b", "bubt")], "bubt"))


def test_retriever_needs_a_university():
    with pytest.raises(ValueError, match="university_id"):
        _sparse([], "")


@pytest.mark.parametrize("mode", ["dense", "sparse", "hybrid"])
def test_built_index_round_trips(tmp_path, monkeypatch, fake_embedder, mode):
    index_dir = _build(tmp_path, "cuet")
    monkeypatch.setenv("RETRIEVAL_MODE", mode)
    assert {c.university_id for c in read_jsonl(index_dir / "chunks.jsonl", Chunk.from_dict)} == {
        "cuet"
    }
    hits = load_retriever(index_dir).retrieve(QUESTION)
    assert hits and {h.university_id for h in hits} == {"cuet"}


def test_corpus_override_cannot_leak(tmp_path, monkeypatch, fake_embedder):
    cuet, bubt = _build(tmp_path, "cuet"), _build(tmp_path, "bubt")
    monkeypatch.setenv("RETRIEVAL_MODE", "sparse")
    monkeypatch.setenv("RETRIEVAL_CORPUS_PATH", str(bubt / "chunks.jsonl"))
    assert load_retriever(cuet).retrieve(QUESTION) == []


def test_index_configs_do_not_share_a_collection():
    owners: dict[str, str] = {}
    for path in sorted(CONFIGS.glob("index.*.yaml")):
        payload = yaml.safe_load(path.read_text())
        collection = payload.get("collection")
        if collection:
            assert collection not in owners, f"{path.name} shares with {owners[collection]}"
            assert collection.startswith(f"{payload['site']}-"), path.name
            owners[collection] = path.name
