"""documents.jsonl -> a searchable index.

Chains chunking, embedding and storage, then writes index_meta.json so the
index can be reopened later. Build this after those three work.

TEAM B OWNS THIS FILE.


Decisions you own
-----------------
* What identifies an index? It should change when something that changes
  results changes, so two settings produce two indexes you can compare — and
  re-running the same settings lands in the same place rather than duplicating.
* How strict are you about bad input? A malformed document that reaches the
  index produces a broken citation much later, somewhere nobody can trace back
  to here.
* What has to be recorded for `load_retriever` to reopen this index later?
  Whatever the answer is, it belongs in IndexMeta.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from engine.contracts.documents import Chunk, CleanDocument
from engine.contracts.jsonio import read_jsonl, write_jsonl
from engine.knowledge.chunking import ChunkConfig, chunk_documents, tokenizer_for
from engine.knowledge.embedding import COHERE_MODEL, Embedder, build_embedder
from engine.knowledge.store import SPARSE_ONLY, IndexMeta, build_store, save_index_meta

log = logging.getLogger(__name__)


@dataclass
class IndexConfig:
    """Read from `configs/index.<site>.yaml`."""

    site: str = "default"
    # Names one of the embedders you register in embedding.py.
    embedding_provider: str = ""
    embedding_model: str = ""
    dimensions: int = 0
    # Names one of the stores you register in store.py.
    backend: str = ""
    # Where the vectors live, when they live on a server. Credentials come
    # from the environment — never put an API key in a committed config.
    collection: str = ""
    recreate_collection: bool = False
    chunk: ChunkConfig = field(default_factory=ChunkConfig)
    # dense, sparse or hybrid; empty leaves it to load_retriever. A sparse
    # index is keyword search only: no embeddings, no vector store, no keys.
    retrieval_mode: str = ""
    # Keyword search matches page titles too, treats credits/credit as one word
    # and ignores the words that only make a question.
    english_search: bool = False
    # Index only documents of these file types ("html", "pdf", ...). Empty: all.
    file_types: list[str] = field(default_factory=list)
    # Give the embedder a passage's page title too. A passage from the middle of a
    # notice often does not say what the notice is about.
    embed_titles: bool = False
    # How many results of each kind a hybrid search fuses. 0 leaves it to load_retriever.
    hybrid_candidate_k: int = 0

    @classmethod
    def from_dict(cls, payload: dict) -> "IndexConfig":
        """The nested `chunk:` block becomes a ChunkConfig."""
        chunk_payload = payload.get("chunk") or {}
        # Keyword search embeds nothing, so no model's limit applies.
        embeds = payload.get("retrieval_mode") != "sparse"
        embedding_model = payload.get("embedding_model") or ""
        if not embedding_model and payload.get("embedding_provider") == "cohere":
            embedding_model = COHERE_MODEL
        tokenizer = tokenizer_for(embedding_model) if embeds else ""
        chunk_config = ChunkConfig(
            target_tokens=chunk_payload.get("target_tokens", 350),
            min_tokens=chunk_payload.get("min_tokens", 40),
            tokenizer=chunk_payload.get("tokenizer") or tokenizer,
        )
        return cls(
            site=payload.get("site", "default"),
            embedding_provider=payload.get("embedding_provider", ""),
            embedding_model=payload.get("embedding_model", ""),
            dimensions=payload.get("dimensions", 0),
            backend=payload.get("backend", ""),
            collection=payload.get("collection", ""),
            recreate_collection=payload.get("recreate_collection", False),
            chunk=chunk_config,
            retrieval_mode=payload.get("retrieval_mode") or "",
            english_search=bool(payload.get("english_search", False)),
            file_types=list(payload.get("file_types") or []),
            embed_titles=bool(payload.get("embed_titles", False)),
            hybrid_candidate_k=int(payload.get("hybrid_candidate_k") or 0),
        )


def _default_index_id(config: IndexConfig, documents_path: str | Path) -> str:
    """Derived only from settings that change results — embedder, chunking,
    backend/collection — plus the input file. Same settings + same input land
    in the same directory (re-running is a no-op rebuild, not a duplicate);
    changing any of them produces a new id to compare against the old one."""
    fingerprint = {
        "site": config.site,
        "embedding_provider": config.embedding_provider,
        "embedding_model": config.embedding_model,
        "backend": config.backend,
        "collection": config.collection,
        "chunk": asdict(config.chunk),
        "documents_path": str(Path(documents_path).resolve()),
    }
    # Only when used, so indexes built before these settings keep their ids.
    for key in (
        "retrieval_mode",
        "english_search",
        "file_types",
        "embed_titles",
        "hybrid_candidate_k",
    ):
        if value := getattr(config, key):
            fingerprint[key] = value
    payload = json.dumps(fingerprint, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


# Passages embedded between two saves.
_SAVE_EVERY = 96


def _embed(chunks: list[Chunk], embedder: Embedder, titles: bool, cache: Path) -> np.ndarray:
    """One vector per chunk, embedding only text that this embedder has not seen.

    Vectors are kept in `cache` as they are made. Embedding takes money or, on our
    own machine, over an hour, so neither a new crawl nor a stopped run should have
    to start again.
    """
    texts = [f"{chunk.title}\n{chunk.text}" if titles else chunk.text for chunk in chunks]
    keys = [hashlib.sha256(f"{embedder.name}\0{text}".encode()).hexdigest() for text in texts]
    cache.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(cache)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS vectors (key TEXT PRIMARY KEY, body BLOB)")
        known = {}
        for key in dict.fromkeys(keys):
            if row := db.execute("SELECT body FROM vectors WHERE key = ?", (key,)).fetchone():
                known[key] = np.frombuffer(row[0], dtype=np.float32)
        new = {key: text for key, text in zip(keys, texts) if key not in known}
        # Short ones first: texts of like length embed faster together.
        todo = sorted(new, key=lambda key: len(new[key]))
        log.info("embedding %d passage(s), %d already done", len(todo), len(known))
        for start in range(0, len(todo), _SAVE_EVERY):
            batch = todo[start : start + _SAVE_EVERY]
            rows = np.asarray(embedder.embed([new[key] for key in batch]), dtype=np.float32)
            if rows.shape != (len(batch), embedder.dimensions) or not np.isfinite(rows).all():
                raise ValueError(f"the embedder returned {rows.shape} for {len(batch)} texts")
            known.update(zip(batch, rows))
            with db:
                db.executemany(
                    "INSERT OR REPLACE INTO vectors VALUES (?, ?)",
                    [(key, row.tobytes()) for key, row in zip(batch, rows)],
                )
            log.info("embedded %d of %d", start + len(batch), len(todo))
    return np.stack([known[key] for key in keys])


def build_index(
    documents_path: str | Path,
    out_root: str | Path = "data",
    config: IndexConfig | None = None,
    index_id: str | None = None,
) -> Path:
    """Read documents.jsonl, chunk, embed, store. Returns the index directory.

    Chains chunking, embedding and storage, then records enough in
    `index_meta.json` that `load_retriever` can reopen what you built.

    Two things worth being strict about:

      * Validate every row before indexing and refuse the whole file if any
        fails. A bad row that reaches the index produces a broken citation much
        later, somewhere nobody can trace back to here.
      * `index_id` should be derived from the inputs that change results, so
        re-running with the same settings lands in the same place and changing
        a setting gives you a new index to compare against the old one.
    """
    config = config or IndexConfig()
    documents_path = Path(documents_path)
    if not config.site.strip():
        raise ValueError("Index config has an empty `site`; it identifies the university")

    docs = list(read_jsonl(documents_path, factory=CleanDocument.from_dict))
    if not docs:
        raise ValueError(f"No documents found in {documents_path}")
    if config.file_types:
        docs = [doc for doc in docs if doc.file_type in config.file_types]
        if not docs:
            raise ValueError(f"{documents_path} has no {'/'.join(config.file_types)} documents")

    problems = []
    for doc in docs:
        problems.extend(f"{doc.doc_id or '<no id>'}: {p}" for p in doc.validate())
        if doc.university_id and doc.university_id != config.site:
            problems.append(
                f"{doc.doc_id}: belongs to {doc.university_id!r}, not {config.site!r}"
            )
    if problems:
        preview = "\n  ".join(problems[:10])
        raise ValueError(
            f"{len(problems)} invalid document(s) in {documents_path}, refusing to index:\n  {preview}"
        )

    chunks = chunk_documents(docs, config.chunk)
    if not chunks:
        raise ValueError(f"Chunking produced zero chunks from {len(docs)} document(s)")
    for chunk in chunks:
        chunk.university_id = config.site

    sparse_only = config.retrieval_mode == "sparse"
    if not sparse_only:
        embedder = build_embedder(
            provider=config.embedding_provider,
            model=config.embedding_model,
            dimensions=config.dimensions,
        )
        cache = Path(out_root) / "index" / config.site / "vectors.db"
        vectors = _embed(chunks, embedder, config.embed_titles, cache)

    resolved_id = index_id or _default_index_id(config, documents_path)
    index_dir = Path(out_root) / "index" / config.site / resolved_id
    index_dir.mkdir(parents=True, exist_ok=True)

    backend = SPARSE_ONLY if sparse_only else config.backend or "numpy"
    if not sparse_only:
        store = build_store(
            backend=backend,
            dimensions=embedder.dimensions,
            collection=config.collection,
            recreate=config.recreate_collection,
            ensure=True,
        )
        store.add(chunks, vectors)
        store.save(index_dir)
    # Keep the chunk text beside the index so sparse/hybrid retrieval can use it.
    write_jsonl(index_dir / "chunks.jsonl", chunks)

    meta = IndexMeta(
        index_id=resolved_id,
        site=config.site,
        embedder="" if sparse_only else embedder.name,
        dimensions=0 if sparse_only else embedder.dimensions,
        chunk_count=len(chunks),
        doc_count=len(docs),
        built_at=datetime.now(timezone.utc).isoformat(),
        source_documents=str(documents_path),
        config=asdict(config),
        backend=backend,
        collection=config.collection,
    )
    save_index_meta(index_dir, meta)

    log.info(
        "built index %s (%s): %d document(s) -> %d chunk(s), embedder=%s, backend=%s",
        resolved_id,
        config.site,
        len(docs),
        len(chunks),
        meta.embedder or "none",
        backend,
    )
    return index_dir