"""The shape of a generated answer. Citations are mandatory, not decorative:
the evaluation team grades them, so an answer without them scores zero."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Citation:
    doc_id: str
    chunk_id: str
    canonical_url: str
    title: str = ""
    section_path: list[str] = field(default_factory=list)
    quote: str = ""
    # When it was posted, as 2026-12-05. Empty for what has no date.
    published: str = ""
    # The pages of a PDF it is on, from 1. 0 for anything else.
    page_start: int = 0
    page_end: int = 0
    # The page of the website that links to it, if it is a file.
    listed_on: str = ""
    # Saved pictures of those pages, as paths. Only when they were asked for.
    pictures: list[str] = field(default_factory=list)

    @property
    def link(self) -> str:
        """The address, opening a PDF at the page. Browsers understand `#page=4`."""
        if self.page_start and "#" not in self.canonical_url:
            return f"{self.canonical_url}#page={self.page_start}"
        return self.canonical_url


@dataclass
class Answer:
    question: str
    text: str
    citations: list[Citation] = field(default_factory=list)
    # True when the system correctly declines because the context does not
    # support an answer. Refusing well is a feature and is scored as one.
    refused: bool = False
    retrieved_chunk_ids: list[str] = field(default_factory=list)
    model: str = ""
    provider: str = ""
    latency_ms: int = 0
    usage: dict = field(default_factory=dict)
    # True when it rests on a notice, news item or event from before the recent ones.
    from_past: bool = False
    # For a refusal: older items that may hold the answer but were never read.
    related: list[Citation] = field(default_factory=list)
