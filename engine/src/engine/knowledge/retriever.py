"""Dense, sparse and hybrid retrieval for Cortex."""

from __future__ import annotations

import logging
import math
import os
import re
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from engine.contracts.documents import Chunk
from engine.knowledge.store import resolve_index
from engine.contracts.jsonio import read_jsonl
from engine.contracts.retrieval import RetrievedChunk
from engine.knowledge.embedding import Embedder, build_embedder
from engine.knowledge.store import SPARSE_ONLY, NumpyStore, QdrantStore, load_index_meta
from engine.knowledge.period import current as current_period
from engine.knowledge.words import asked_terms, stem, words


log = logging.getLogger(__name__)

_VALID_MODES = {"dense", "sparse", "hybrid"}


def _clean_question(question: str) -> str:
    return re.sub(r"\s+", " ", question or "").strip()


def _only_university(
    results: list[tuple[Chunk, float]],
    university_id: str,
    source: str,
) -> list[tuple[Chunk, float]]:
    """Drop every result that belongs to another university.

    A chunk with no university_id cannot be verified, so it raises: dropping
    it would make an index built before the field existed look merely empty.
    """
    kept = []
    foreign: set[str] = set()

    for chunk, score in results:
        if not chunk.university_id:
            raise ValueError(
                f"{source}: chunk {chunk.chunk_id} has no university_id, so it "
                f"cannot be confirmed as {university_id!r}. This index predates "
                "the university check; rebuild it with `engine index`."
            )
        if chunk.university_id == university_id:
            kept.append((chunk, score))
        else:
            foreign.add(chunk.university_id)

    if foreign:
        log.error(
            "%s: rejected %d chunk(s) from %s while serving %r",
            source,
            len(results) - len(kept),
            sorted(foreign),
            university_id,
        )

    return kept


def _require_university(university_id: str) -> str:
    if not university_id:
        raise ValueError("A retriever needs the university_id it serves")
    return university_id


def _listed_on(chunk: Chunk) -> str:
    """CUET's files say which pages link to them, others have the page as their section."""
    if chunk.file_type in ("", "html"):
        return ""
    pages = [*(chunk.meta.get("linked_from") or []), *chunk.section_path[:1]]
    return next((page for page in pages if page.startswith(("http://", "https://"))), "")


def _to_retrieved(chunk: Chunk, score: float) -> RetrievedChunk:
    on_pages = chunk.file_type == "pdf"  # Docling counts sheets and slides too
    return RetrievedChunk(
        chunk_id=chunk.chunk_id,
        doc_id=chunk.doc_id,
        text=chunk.text,
        score=float(score),
        canonical_url=chunk.canonical_url,
        title=chunk.title,
        section_path=list(chunk.section_path),
        university_id=chunk.university_id,
        published=chunk.published,
        page_start=chunk.meta.get("page_start", 0) if on_pages else 0,
        page_end=chunk.meta.get("page_end", 0) if on_pages else 0,
        listed_on=_listed_on(chunk),
    )


# ============================================================
# DENSE RETRIEVAL
# ============================================================


class DenseRetriever:
    """Query embedding + existing vector-store search."""

    # Its scores mean the same whatever the wording or the language.
    one_scale = True

    def __init__(
        self,
        store,
        embedder: Embedder,
        index_id: str = "",
        *,
        university_id: str,
    ):
        self.university_id = _require_university(university_id)
        self.store = store
        self.embedder = embedder
        self.index_id = index_id

    def retrieve(
        self,
        question: str,
        top_k: int = 5,
    ) -> list[RetrievedChunk]:

        question = _clean_question(question)
        top_k = max(0, int(top_k))

        if not question or top_k == 0:
            return []

        vector = self.embedder.embed([question])[0]

        results = self.store.search(
            vector,
            top_k,
            period=current_period(),
        )
        results = _only_university(
            results,
            self.university_id,
            f"index {self.index_id or '<unnamed>'}",
        )

        return [
            _to_retrieved(chunk, score)
            for chunk, score in results
        ]


# Keep compatibility with existing project imports.
VectorRetriever = DenseRetriever


# ============================================================
# SPARSE RETRIEVAL — BM25
# ============================================================


class SparseRetriever:
    """BM25 lexical retriever implemented without an external BM25 library."""

    def __init__(
        self,
        chunks: list[Chunk],
        k1: float = 1.5,
        b: float = 0.75,
        *,
        university_id: str,
        source: str = "sparse corpus",
        english_search: bool = False,
        index_id: str = "",
    ):
        self.index_id = index_id
        self.english_search = english_search

        if k1 <= 0:
            raise ValueError("BM25 k1 must be greater than 0")

        if not 0 <= b <= 1:
            raise ValueError("BM25 b must be between 0 and 1")

        self.k1 = float(k1)
        self.b = float(b)

        self.university_id = _require_university(university_id)

        # Checked once here, before scoring, so another university's text
        # cannot influence BM25 term statistics either.
        self._chunks = [
            chunk
            for chunk, _ in _only_university(
                [(chunk, 0.0) for chunk in chunks],
                self.university_id,
                source,
            )
        ]

        self._doc_tokens = [
            self._terms(f"{chunk.title}\n{chunk.text}" if english_search else chunk.text)
            for chunk in self._chunks
        ]

        self._doc_len = [
            len(tokens)
            for tokens in self._doc_tokens
        ]

        self._avgdl = (
            sum(self._doc_len) / len(self._doc_len)
            if self._doc_len
            else 0.0
        )

        # term -> {document index -> frequency}
        self._postings: dict[str, dict[int, int]] = defaultdict(dict)

        for doc_idx, tokens in enumerate(self._doc_tokens):

            frequencies: dict[str, int] = defaultdict(int)

            for token in tokens:
                frequencies[token] += 1

            for token, frequency in frequencies.items():
                self._postings[token][doc_idx] = frequency

        n_docs = len(self._doc_tokens)

        self._idf: dict[str, float] = {
            term: math.log(
                (
                    n_docs
                    - len(postings)
                    + 0.5
                )
                / (
                    len(postings)
                    + 0.5
                )
                + 1.0
            )
            for term, postings in self._postings.items()
        }

    @property
    def doc_ids(self) -> set[str]:
        return {chunk.doc_id for chunk in self._chunks}

    def _terms(self, text: str) -> list[str]:
        found = words(text)
        return [stem(word) for word in found] if self.english_search else found

    def retrieve(
        self,
        question: str,
        top_k: int = 5,
    ) -> list[RetrievedChunk]:

        question = _clean_question(question)
        top_k = max(0, int(top_k))

        if not question or not self._chunks or top_k == 0:
            return []

        scores: dict[int, float] = defaultdict(float)

        # Score each unique query term once.
        query_terms = dict.fromkeys(
            asked_terms(question, self.university_id)
            if self.english_search
            else self._terms(question)
        )

        for term in query_terms:

            postings = self._postings.get(term)
            idf = self._idf.get(term)

            if not postings or idf is None:
                continue

            for doc_idx, frequency in postings.items():

                doc_length = self._doc_len[doc_idx]

                denominator = (
                    frequency
                    + self.k1
                    * (
                        1.0
                        - self.b
                        + self.b
                        * doc_length
                        / (
                            self._avgdl
                            if self._avgdl > 0
                            else 1.0
                        )
                    )
                )

                scores[doc_idx] += (
                    idf
                    * frequency
                    * (self.k1 + 1.0)
                    / denominator
                )

        period = current_period()
        if period is not None:
            scores = {
                doc_idx: score
                for doc_idx, score in scores.items()
                if period.holds(self._chunks[doc_idx].published)
            }

        ranked = sorted(
            scores.items(),
            key=lambda item: (
                -item[1],
                self._chunks[item[0]].chunk_id,
            ),
        )[:top_k]

        return [
            _to_retrieved(
                self._chunks[doc_idx],
                score,
            )
            for doc_idx, score in ranked
        ]

    @classmethod
    def load(
        cls,
        chunks_path: str | Path,
        *,
        k1: float = 1.5,
        b: float = 0.75,
        university_id: str,
        english_search: bool = False,
        index_id: str = "",
    ) -> "SparseRetriever":

        chunks_path = Path(chunks_path)

        if not chunks_path.exists():
            raise FileNotFoundError(
                f"{chunks_path} does not exist. "
                "Sparse retrieval requires the chunks.jsonl "
                "for the same corpus used by dense retrieval."
            )

        chunks = list(
            read_jsonl(
                chunks_path,
                factory=Chunk.from_dict,
            )
        )

        log.info(
            "loaded %d chunks for BM25 from %s",
            len(chunks),
            chunks_path,
        )

        return cls(
            chunks,
            k1=k1,
            b=b,
            university_id=university_id,
            source=str(chunks_path),
            english_search=english_search,
            index_id=index_id,
        )


# ============================================================
# HYBRID RETRIEVAL — RRF
# ============================================================


def reciprocal_rank_fusion(
    ranked_lists: list[list[RetrievedChunk]],
    k: int = 60,
) -> list[RetrievedChunk]:

    if k < 0:
        raise ValueError("RRF k must be >= 0")

    fused_scores: dict[str, float] = defaultdict(float)
    chunks_by_id: dict[str, RetrievedChunk] = {}

    for ranked in ranked_lists:

        for rank, chunk in enumerate(
            ranked,
            start=1,
        ):
            fused_scores[chunk.chunk_id] += (
                1.0 / (k + rank)
            )

            chunks_by_id.setdefault(
                chunk.chunk_id,
                chunk,
            )

    ordered_ids = sorted(
        fused_scores,
        key=lambda chunk_id: (
            -fused_scores[chunk_id],
            chunk_id,
        ),
    )

    return [
        replace(chunks_by_id[chunk_id], score=float(fused_scores[chunk_id]))
        for chunk_id in ordered_ids
    ]


class HybridRetriever:
    """Dense + BM25 candidates combined using RRF."""

    def __init__(
        self,
        dense: DenseRetriever,
        sparse: SparseRetriever,
        candidate_k: int = 20,
        rrf_k: int = 60,
    ):
        if dense.university_id != sparse.university_id:
            raise ValueError(
                f"Dense retrieval serves {dense.university_id!r} but sparse "
                f"serves {sparse.university_id!r}"
            )

        self.university_id = dense.university_id
        self.dense = dense
        self.sparse = sparse
        self.candidate_k = max(
            1,
            int(candidate_k),
        )
        self.rrf_k = max(
            0,
            int(rrf_k),
        )

    @property
    def doc_ids(self) -> set[str]:
        return self.sparse.doc_ids

    @property
    def index_id(self) -> str:
        return self.dense.index_id

    def candidates(
        self,
        question: str,
        top_k: int = 5,
    ) -> tuple[list[RetrievedChunk], list[RetrievedChunk]]:
        """What the question's words find, and what its meaning finds.

        Apart, so that a question worded in two languages can have each kind of
        result merged with its like before the two kinds are fused.
        """
        depth = max(top_k, self.candidate_k)
        return (
            self.sparse.retrieve(question, top_k=depth),
            self.dense.retrieve(question, top_k=depth),
        )

    def fuse(
        self,
        by_words: list[RetrievedChunk],
        by_meaning: list[RetrievedChunk],
        top_k: int,
    ) -> list[RetrievedChunk]:
        depth = max(top_k, self.candidate_k)
        return reciprocal_rank_fusion([by_words[:depth], by_meaning[:depth]], k=self.rrf_k)[:top_k]

    def retrieve(
        self,
        question: str,
        top_k: int = 5,
    ) -> list[RetrievedChunk]:

        question = _clean_question(question)
        top_k = max(0, int(top_k))

        if not question or top_k == 0:
            return []

        return self.fuse(*self.candidates(question, top_k), top_k)


# ============================================================
# LOADING
# ============================================================


def _selected_mode(config: dict) -> str:
    """
    Priority:
    1. RETRIEVAL_MODE environment variable
    2. index metadata config
    3. dense
    """

    mode = (
        os.environ.get("RETRIEVAL_MODE")
        or config.get("retrieval_mode")
        or "dense"
    )

    mode = str(mode).strip().lower()

    if mode not in _VALID_MODES:
        raise ValueError(
            f"Unknown retrieval mode {mode!r}. "
            "Use dense, sparse, or hybrid."
        )

    return mode


def _resolve_corpus_path(
    *,
    index_dir: Path,
    site: str,
    corpus_root: str | Path,
    corpus_path: str | Path | None,
) -> Path:

    explicit_path = (
        corpus_path
        or os.environ.get(
            "RETRIEVAL_CORPUS_PATH"
        )
    )

    if explicit_path:

        path = Path(explicit_path)

        if path.exists():
            return path

        raise FileNotFoundError(
            f"Corpus file does not exist: {path}"
        )

    candidates = [
        index_dir / "chunks.jsonl",
        Path(corpus_root)
        / site
        / "chunks.jsonl",
    ]

    for path in candidates:
        if path.exists():
            return path

    attempted = "\n".join(
        f" - {path}"
        for path in candidates
    )

    raise FileNotFoundError(
        "Could not find chunks.jsonl for sparse/hybrid retrieval.\n"
        f"Tried:\n{attempted}\n\n"
        "Set RETRIEVAL_CORPUS_PATH to the chunks.jsonl "
        "for the SAME corpus used by dense retrieval."
    )


def _build_dense(
    meta,
    config: dict,
    index_dir: Path,
) -> DenseRetriever:

    embedder = build_embedder(
        provider=config.get(
            "embedding_provider",
            "",
        ),
        model=config.get(
            "embedding_model",
            "",
        ),
        dimensions=meta.dimensions,
    )

    if embedder.dimensions != meta.dimensions:
        raise ValueError(
            f"{index_dir}: query embedder has "
            f"{embedder.dimensions} dimensions "
            f"but the index has {meta.dimensions}"
        )

    backend = meta.backend or "numpy"

    if backend == "numpy":

        store = NumpyStore.load(
            index_dir
        )

    elif backend == "qdrant":

        store = QdrantStore(
            collection=meta.collection,
            dimensions=meta.dimensions,
            ensure=False,
        )

    else:

        raise ValueError(
            f"Unknown index backend: {backend!r}"
        )

    return DenseRetriever(
        store=store,
        embedder=embedder,
        index_id=meta.index_id,
        university_id=meta.site,
    )


def load_retriever(
    index_dir: str | Path,
    corpus_root: str | Path = "scratch/corpus",
    corpus_path: str | Path | None = None,
) -> DenseRetriever | SparseRetriever | HybridRetriever:

    index_dir = resolve_index(index_dir)

    meta = load_index_meta(
        index_dir
    )

    config = meta.config or {}

    mode = _selected_mode(
        config
    )

    log.info(
        "loading index %s in %s mode",
        meta.index_id,
        mode,
    )

    if meta.backend == SPARSE_ONLY and mode != "sparse":
        raise ValueError(
            f"{index_dir} was built for keyword search only and holds no vectors, "
            f"so it cannot run in {mode} mode. Rebuild it with an embedding provider."
        )
    english_search = bool(config.get("english_search", False))

    # Sparse does not require Cohere/Qdrant.
    if mode == "sparse":

        chunks_path = _resolve_corpus_path(
            index_dir=index_dir,
            site=meta.site,
            corpus_root=corpus_root,
            corpus_path=corpus_path,
        )

        return SparseRetriever.load(
            chunks_path,
            university_id=meta.site,
            english_search=english_search,
            index_id=meta.index_id,
        )

    dense = _build_dense(
        meta,
        config,
        index_dir,
    )

    if mode == "dense":
        return dense

    # Hybrid retrieval
    chunks_path = _resolve_corpus_path(
        index_dir=index_dir,
        site=meta.site,
        corpus_root=corpus_root,
        corpus_path=corpus_path,
    )

    sparse = SparseRetriever.load(
        chunks_path,
        university_id=meta.site,
        english_search=english_search,
    )

    return HybridRetriever(
        dense=dense,
        sparse=sparse,
        candidate_k=int(
            config.get("hybrid_candidate_k") or 20
        ),
        rrf_k=int(
            config.get(
                "rrf_k",
                60,
            )
        ),
    )