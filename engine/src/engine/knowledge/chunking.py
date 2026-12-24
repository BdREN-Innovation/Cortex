"""Documents -> chunks.

A chunk is the unit that gets embedded, retrieved and shown to the model. How
you cut them decides more about answer quality than almost anything else you
will choose.

TEAM B OWNS THIS FILE.

How it is done here
-------------------
Docling's `HybridChunker` does the cutting. It keeps to a number of tokens, cuts
at headings, paragraphs and sentences before it cuts anywhere else, and starts
each chunk with the headings it is under. A table is cut between rows, and each
part starts with the column names. A row too long for one chunk is written as
`name: value` pairs instead.

It works on Docling's own kind of document. `CleanDocument.text` is turned into
one here, so web pages, scans read by OCR and Office files are all cut the same
way. Column names are expected in the first row of a table: `tables.py` sees to
that when the file is read.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from docling_core.transforms.chunker.hierarchical_chunker import (
    ChunkingDocSerializer,
    ChunkingSerializerProvider,
)
from docling_core.transforms.chunker.hybrid_chunker import HybridChunker
from docling_core.transforms.chunker.tokenizer.base import BaseTokenizer
from docling_core.transforms.serializer.common import create_ser_result
from docling_core.transforms.serializer.markdown import (
    MarkdownTableSerializer,
    MarkdownTextSerializer,
)
from docling_core.types.doc.document import DoclingDocument, TableData
from docling_core.types.doc.labels import DocItemLabel

from engine.contracts.documents import Chunk, CleanDocument


@dataclass
class ChunkConfig:
    # The most a chunk may hold, headings included. Embedding models cut off or
    # refuse what is over their own limit: 512 for Cohere's v3 models.
    target_tokens: int = 350
    # Chunks do not overlap: each repeats its headings instead. Read from older
    # configs, and not used.
    overlap_tokens: int = 0
    # A chunk smaller than this joins the one before it, if both fit in one.
    min_tokens: int = 40
    # Hugging Face name of the tokenizer to count with. Empty: `estimate_tokens`.
    tokenizer: str = ""


# ── Counting tokens ────────────────────────────────────────────────────────

# Embedding model -> its tokenizer. Any other model is counted by estimate.
_TOKENIZERS = {
    "embed-multilingual-v3.0": "FacebookAI/xlm-roberta-base",
    "embed-multilingual-light-v3.0": "FacebookAI/xlm-roberta-base",
}

_PIECE = re.compile(r"([A-Za-z]+)|(\d+)|([^\W\d_]+(?:[\u0981-\u09e3]+[^\W\d_]*)*)|(\s?[^\w\s]|_)")


def tokenizer_for(embedding_model: str) -> str:
    return _TOKENIZERS.get(embedding_model, "")


def estimate_tokens(text: str) -> int:
    """Tokens without a tokenizer, which would have to be downloaded.

    Checked against the tokenizer of Cohere's multilingual model on CUET's pages
    and files. Characters divided by four, the usual guess, is less than half of
    the real number for tables and Bangla.
    """
    total = 0
    for latin, digits, letters, symbol in _PIECE.findall(text):
        if latin:
            total += 1 + (len(latin) - 1) // 4
        elif digits:
            total += (len(digits) + 1) // 2
        elif letters:
            total += 1 + (len(letters) - 1) // 4
        else:
            total += len(symbol)
    return max(1, total)


@lru_cache(maxsize=4)
def _counter(tokenizer: str) -> Callable[[str], int]:
    if not tokenizer:
        return estimate_tokens

    from tokenizers import Tokenizer

    # Not replaced by the estimate if this fails: chunks cut in another way
    # would all have to be embedded again.
    loaded = Tokenizer.from_pretrained(tokenizer)
    loaded.no_truncation()
    return lambda text: len(loaded.encode(text, add_special_tokens=False).ids)


class _Tokens(BaseTokenizer):
    count: Callable[[str], int]
    limit: int

    def count_tokens(self, text: str) -> int:
        return self.count(text) if text else 0

    def get_max_tokens(self) -> int:
        return self.limit

    def get_tokenizer(self) -> Any:
        return self.count


# ── CleanDocument.text -> Docling's document ───────────────────────────────

_HEADING = re.compile(r"(#{1,6})\s+(\S.*)")
# A longer "column name" is a paragraph in a table that only lays out the page.
MAX_NAME_TOKENS = 100
_ROW = r"\|.*\|[ \t]*$"
_RULE = r"\|(?:[ \t]*:?-+:?[ \t]*\|)+[ \t]*$"
# A row with a rule under it starts the next table, even with no line between.
_BLOCK = re.compile(
    rf"(?P<table>^{_ROW}\n{_RULE}(?:\n{_ROW}(?!\n{_RULE}))*)"
    r"|(?P<heading>^#{1,6}[ \t]+\S.*$)",
    re.MULTILINE,
)


def _blocks(text: str) -> Iterator[tuple[str, int, str]]:
    """(kind, offset, text) of each table, heading and paragraph, in order."""

    def paragraphs(start: int, end: int) -> Iterator[tuple[str, int, str]]:
        for found in re.finditer(r"\S(?:.|\n(?!\s*\n))*", text[start:end]):
            yield "text", start + found.start(), found.group().rstrip()

    position = 0
    for block in _BLOCK.finditer(text):
        yield from paragraphs(position, block.start())
        yield str(block.lastgroup), block.start(), block.group()
        position = block.end()
    yield from paragraphs(position, len(text))


def _is_layout(table: str) -> bool:
    """Not data: one column, one row, or whole paragraphs where names would be."""
    first, *rest = table.split("\n")
    names = _cells(first)
    return len(names) < 2 or len(rest) < 2 or max(map(estimate_tokens, names)) > MAX_NAME_TOKENS


def _cells(row: str) -> list[str]:
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", row.strip()[1:-1])]


def _is_too_wide(table: str, count: Callable[[str], int], limit: int) -> bool:
    names, rule, *rows = table.split("\n")
    fixed = count(f"{names}\n{rule}\n")
    return any(fixed + count(row) > limit for row in rows)


def _records(table: str, count: Callable[[str], int], limit: int) -> Iterator[str]:
    """`Name: value; Name: value` for each row, starting every part with the first.

    Docling would cut such a table between columns, and all parts but one would
    no longer say which row they are about.
    """
    first, _, *rows = table.split("\n")
    names = _cells(first)
    for row in rows:
        pairs = [f"{n}: {c}" if n else c for n, c in zip(names, _cells(row)) if c]
        if not pairs:
            continue
        record = pairs[0]
        for pair in pairs[1:]:
            if record != pairs[0] and count(f"{record}; {pair}") > limit:
                yield record
                record = pairs[0]
            record += f"; {pair}"
        yield record


class _AsWritten(MarkdownTextSerializer):
    """The text is Markdown already, so nothing in it is escaped again."""

    def serialize(self, *, item, doc_serializer, doc, **kwargs):
        return create_ser_result(text=item.text, span_source=item)


class _TableAsWritten(MarkdownTableSerializer):
    def __init__(self, texts: dict[str, str]):
        self._texts = texts

    def serialize(self, *, item, doc_serializer, doc, **kwargs):
        return create_ser_result(text=self._texts[item.self_ref], span_source=item)


class _Provider(ChunkingSerializerProvider):
    def __init__(self, tables: dict[str, str]):
        self._tables = tables

    def get_serializer(self, doc: DoclingDocument) -> ChunkingDocSerializer:
        return ChunkingDocSerializer(
            doc=doc,
            text_serializer=_AsWritten(),
            table_serializer=_TableAsWritten(texts=self._tables),
        )


def _cut(text: str, config: ChunkConfig) -> list[tuple[str, list[int]]]:
    """(text, offsets of the blocks it came from) of each chunk."""
    count = _counter(config.tokenizer)
    doc = DoclingDocument(name="document")
    offsets: dict[str, int] = {}
    tables: dict[str, str] = {}

    def add_text(words: str, offset: int) -> None:
        if words:
            offsets[doc.add_text(label=DocItemLabel.TEXT, text=words).self_ref] = offset

    for kind, offset, block in _blocks(text):
        if kind == "table" and _is_layout(block):
            names, _, *rows = block.split("\n")
            cells = [cell for row in (names, *rows) for cell in _cells(row) if cell]
            add_text("\n".join(cells), offset)
            continue
        if kind == "table" and _is_too_wide(block, count, config.target_tokens):
            for record in _records(block, count, config.target_tokens // 2):
                add_text(record, offset)
            continue
        if kind == "table":
            item = doc.add_table(data=TableData(num_rows=0, num_cols=0, table_cells=[]))
            tables[item.self_ref] = block
        elif kind == "heading":
            marks, words = _HEADING.fullmatch(block.strip()).groups()
            # Headings are repeated on each chunk, and Docling drops all of them
            # when they do not fit. A long one is a paragraph.
            if count(words) > config.target_tokens // 6:
                add_text(words, offset)
                continue
            item = doc.add_heading(text=words, level=len(marks))
        else:
            add_text(block, offset)
            continue
        offsets[item.self_ref] = offset

    chunker = HybridChunker(
        tokenizer=_Tokens(count=count, limit=config.target_tokens),
        serializer_provider=_Provider(tables),
        always_emit_headings=True,
    )
    pieces: list[tuple[str, list[int]]] = []
    for chunk in chunker.chunk(doc):
        piece = chunker.contextualize(chunk).strip()
        origins = [offsets[item.self_ref] for item in chunk.meta.doc_items]
        if not piece:
            continue
        if pieces and min(count(piece), count(pieces[-1][0])) < config.min_tokens:
            joined = f"{pieces[-1][0]}\n\n{piece}"
            if count(joined) <= config.target_tokens:
                pieces[-1] = (joined, pieces[-1][1] + origins)
                continue
        pieces.append((piece, origins))
    return pieces


# ── Chunks ─────────────────────────────────────────────────────────────────


def _chunk_id(doc_id: str, ordinal: int) -> str:
    """Stable across re-indexing runs: derived only from doc_id + position,
    never from wall-clock time or run-specific state."""
    return hashlib.sha256(f"{doc_id}:{ordinal}".encode("utf-8")).hexdigest()[:16]


def _page_span(page_offsets: list[list[int]], origins: list[int]) -> dict:
    """The file pages a chunk covers, so a citation can say "page 4"."""
    pages = [
        [page for offset, page in page_offsets if offset <= origin][-1:] for origin in origins
    ]
    found = [page for on in pages for page in on]
    return {"page_start": min(found), "page_end": max(found)} if found else {}


def chunk_document(doc: CleanDocument, config: ChunkConfig | None = None) -> list[Chunk]:
    config = config or ChunkConfig()
    if not doc.text.strip():
        return []

    # Offsets describe the whole document; each chunk keeps only its own pages.
    meta = {key: value for key, value in doc.meta.items() if key != "page_offsets"}
    page_offsets = doc.meta.get("page_offsets") or []
    count = _counter(config.tokenizer)

    return [
        Chunk(
            chunk_id=_chunk_id(doc.doc_id, ordinal),
            doc_id=doc.doc_id,
            text=text,
            ordinal=ordinal,
            canonical_url=doc.canonical_url,
            title=doc.title,
            section_path=doc.section_path,
            token_estimate=count(text),
            meta={**meta, **_page_span(page_offsets, origins)},
        )
        for ordinal, (text, origins) in enumerate(_cut(doc.text, config))
    ]


def chunk_documents(docs: list[CleanDocument], config: ChunkConfig | None = None) -> list[Chunk]:
    out: list[Chunk] = []
    for doc in docs:
        out.extend(chunk_document(doc, config))
    return out
