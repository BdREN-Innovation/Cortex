"""Team B: raw captured bytes -> CleanDocuments -> a searchable index -> answers."""

from engine.knowledge.documents import ExtractConfig, extract_documents
from engine.knowledge.extraction import SiteSelectors, extract
from engine.knowledge.rag import RagConfig, answer
from engine.knowledge.retriever import VectorRetriever, load_retriever

__all__ = [
    "ExtractConfig",
    "extract_documents",
    "SiteSelectors",
    "extract",
    "ChunkConfig",
    "chunk_documents",
    "VectorRetriever",
    "load_retriever",
    "RagConfig",
    "answer",
]


def __getattr__(name: str):
    # Loading Docling's chunker takes seconds, and asking a question does not cut anything.
    if name in ("ChunkConfig", "chunk_documents"):
        from engine.knowledge import chunking

        return getattr(chunking, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
