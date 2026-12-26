"""Search that prefers the files a question describes.

A university's graph knows each file's type, department and date. A file that
shares one with the question moves up a little. It is a preference and never a
filter: a label can be missing or a question misread, and the right file must
still be found then. In CUET's trial a filter lost more files than it promoted.
"""

from __future__ import annotations

import logging
from dataclasses import replace

from engine.contracts.retrieval import RetrievedChunk, Retriever
from engine.knowledge.file_labels import Units, types_asked, years_in
from engine.knowledge.graph_answers import GraphAnswers
from engine.knowledge.retriever import HybridRetriever

log = logging.getLogger(__name__)

# Passages looked at, so that a file far down can still come up.
POOL = 400


def with_boost(retriever: Retriever, graph: GraphAnswers, boost: float) -> Retriever:
    """A retriever that prefers the files a question describes.

    In a hybrid index only the word search is boosted. Its results are fused with
    the search by meaning by rank, and the scores after that are too close
    together for a boost to be a mild preference.
    """
    if isinstance(retriever, HybridRetriever):
        return HybridRetriever(
            retriever.dense,
            GraphBoost(retriever.sparse, graph, boost),
            retriever.candidate_k,
            retriever.rrf_k,
        )
    return GraphBoost(retriever, graph, boost)


class GraphBoost:
    """A retriever around another one."""

    def __init__(self, inner: Retriever, graph: GraphAnswers, boost: float) -> None:
        served = getattr(inner, "university_id", "")
        if served != graph.university_id:
            raise ValueError(
                f"The graph is for {graph.university_id!r} but the index is for {served!r}"
            )
        if boost < 0:
            raise ValueError("graph_boost must not be negative")
        self.inner = inner
        self.boost = boost
        self.university_id = served
        self.index_id = getattr(inner, "index_id", "")
        self.one_scale = getattr(inner, "one_scale", False)
        self.units = Units(
            (
                (id, graph.name[id], graph.attributes.get((id, "code"), ("",))[0])
                for id, kind in graph.kind.items()
                if kind in ("department", "institute")
            ),
            typed=True,
        )
        self.labels: dict[str, tuple[str, set[str], set[str]]] = {}  # type, units, years
        for id, kind in graph.kind.items():
            if kind != "file":
                continue
            # Its title says whom a file concerns better than who posted it does.
            about = {unit for unit, _ in graph.outgoing.get((id, "ABOUT"), ())}
            posted = {unit for unit, _ in graph.outgoing.get((id, "ISSUED_BY"), ())}
            posted_on = graph.attributes.get((id, "date"), ("",))[0]
            self.labels[id.split(":", 1)[1]] = (
                graph.attributes.get((id, "type"), ("",))[0],
                about or posted,
                years_in(graph.name[id]) | ({posted_on[:4]} if posted_on else set()),
            )

        indexed = getattr(inner, "doc_ids", None)  # a dense index does not say
        if boost and not self.labels:
            log.warning("graph_boost does nothing: the graph lists no files, build it again")
        elif boost and indexed is not None and indexed.isdisjoint(self.labels):
            log.warning("graph_boost does nothing: none of the graph's files are in the index")

    def retrieve(self, question: str, top_k: int = 5) -> list[RetrievedChunk]:
        types, units = types_asked(question), set(self.units.named_in(question))
        years = years_in(question)
        if top_k <= 0 or not (types or units or years):
            return self.inner.retrieve(question, top_k=top_k)

        def boosted(chunk: RetrievedChunk) -> RetrievedChunk:
            type, about, when = self.labels.get(chunk.doc_id, ("", set(), set()))
            shared = (type in types) + bool(about & units) + bool(when & years)
            gain = (1 + self.boost) ** shared - 1
            return replace(chunk, score=chunk.score + abs(chunk.score) * gain)

        pool = max(top_k, POOL)
        found = [boosted(chunk) for chunk in self.inner.retrieve(question, top_k=pool)]
        return sorted(found, key=lambda chunk: -chunk.score)[:top_k]
