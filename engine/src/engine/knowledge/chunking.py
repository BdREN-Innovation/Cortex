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
way. Column names are expected in the first row of a table; `_with_names` sees to
that where a file has a title there, or a list that goes on from the page before.
"""

from __future__ import annotations

import hashlib
import re
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import zip_longest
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


class TokenizerUnavailable(RuntimeError):
    """The tokenizer is not on this machine and cannot be downloaded now."""


@lru_cache(maxsize=4)
def _counter(tokenizer: str) -> Callable[[str], int]:
    if not tokenizer:
        return estimate_tokens

    from tokenizers import Tokenizer

    # Not replaced by the estimate if this fails: chunks cut in another way
    # would all have to be embedded again.
    try:
        loaded = Tokenizer.from_pretrained(tokenizer)
    except Exception as exc:
        raise TokenizerUnavailable(
            f"Could not load the tokenizer {tokenizer!r}. It is downloaded from Hugging Face "
            f"once, and kept in HF_HOME: {exc}"
        ) from exc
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
# A row of "-" alone may be data.
_RULE_OF_NEXT = _RULE.replace("-+", "-{3,}")
# A row with a rule under it starts the next table, even with no line between.
_BLOCK = re.compile(
    rf"(?P<table>^{_ROW}\n{_RULE}(?:\n{_ROW}(?!\n{_RULE_OF_NEXT}))*)"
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


def _number(cell: str) -> int | None:
    """The serial number that is all a cell holds, in digits of any script."""
    found = re.fullmatch(r"(\d+)[.)।]?", cell)
    return int(found[1]) if found else None


def _with_names(
    table: str, before: tuple[list[str], int] | None, is_cut: bool
) -> tuple[str, str, tuple[list[str], int] | None]:
    """(title, table, its names and last number) with names in the first row.

    A PDF's list is one table for each page, often with names on the first only.
    Read as names, the first row of page two would be repeated on each part of it.
    """
    first, rule, *rows = table.split("\n")
    title, names = "", _cells(first)
    number, below = _number(names[0]), _cells(rows[0]) if rows else []
    if number is not None:
        held = None
        if before and len(before[0]) == len(names) and number == before[1] + 1:
            held = before[0]
        elif below and _number(below[0]) == number + 1:
            held = [""] * len(names)
        if held is not None:
            rows.insert(0, first)
            names = held
    elif is_cut and len(names) > 2 and len(set(filter(None, names))) == 1 and len(rows) > 2:
        looks_like_names = (
            2 * sum(map(bool, below)) > len(below)
            and _number(below[0]) is None
            and max(map(estimate_tokens, below)) <= MAX_NAME_TOKENS // 3
        )
        if looks_like_names:
            title, names = next(filter(None, names)), below
            rows.pop(0)
    last = _number(_cells(rows[-1])[0]) if rows else None
    table = "\n".join((f"| {' | '.join(names)} |", rule, *rows))
    return title, table, None if last is None else (names, last)


def _is_too_wide(table: str, count: Callable[[str], int], limit: int) -> bool:
    names, rule, *rows = table.split("\n")
    fixed = count(f"{names}\n{rule}\n")
    return any(fixed + count(row) > limit for row in rows)


def _parts(text: str, count: Callable[[str], int], limit: int) -> Iterator[str]:
    """`text` in pieces of at most `limit` tokens, cut between words."""
    words = deque(text.split())
    part: list[str] = []
    used = 0
    while words:
        word = words.popleft()
        size = count(word)
        if size > limit and len(word) > 1:  # no space to cut at
            words.extendleft((word[len(word) // 2 :], word[: len(word) // 2]))
            continue
        if part and used + size > limit:
            yield " ".join(part)
            part, used = [], 0
        part.append(word)
        used += size
    if part:
        yield " ".join(part)


def _is_data(names: list[str], rows: list[list[str]]) -> bool:
    """The first row of a table without headings: `PHY 151 Optics 3 Credits` over
    `MATH 215 Statistics 4 Credits`. In doubt it holds names."""

    def alike(name: str, cell: str) -> bool:
        if not (re.search(r"\d", name) and re.search(r"\d", cell)):
            return False
        ours, theirs = name.casefold().split(), cell.casefold().split()
        shared = {word for word in set(ours) & set(theirs) if len(word) > 2 and word.isalpha()}
        return bool(shared) and len(theirs) <= 3 * len(ours)

    columns = [
        any(alike(name, row[n]) for row in rows[:5] if n < len(row))
        for n, name in enumerate(names)
        if name
    ]
    return 2 * sum(columns) > len(columns)


def _records(table: str, count: Callable[[str], int], limit: int) -> Iterator[str]:
    """`Name: value; Name: value` for each row, starting every part with the first.

    Docling would cut such a table between columns, and all parts but one would
    no longer say which row they are about.
    """
    first, _, *rows = table.split("\n")
    names = _cells(first)
    if _is_data(names, [_cells(row) for row in rows[:5]]):
        rows.insert(0, first)
        names = [""] * len(names)
    for row in rows:
        label = record = ""
        says_what = False
        # Web pages have rows with more cells than there are names.
        for name, cell in zip_longest(names, _cells(row), fillvalue=""):
            if not cell:
                continue
            start = f"{name}: " if name else ""
            room = max(limit - count(f"{label}; {start}"), limit // 4)
            for part in _parts(cell, count, room) if count(cell) > room else [cell]:
                pair = f"{start}{part}"
                if not label:
                    # What the row is about. In full once, then short if it is long.
                    short = next(_parts(pair, count, limit // 4))
                    label = short if short == " ".join(pair.split()) else f"{short}…"
                    record = pair
                    says_what = _number(cell) is None
                elif not says_what:  # a serial number alone does not
                    short = next(_parts(pair, count, limit // 4))
                    label += f"; {short}" if short == " ".join(pair.split()) else f"; {short}…"
                    record += f"; {pair}"
                    says_what = True
                elif record != label and count(f"{record}; {pair}") > limit:
                    yield record
                    record = f"{label}; {pair}"
                else:
                    record += f"; {pair}"
        if record:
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


def _origins(
    piece: str,
    items: list[str],
    text: str,
    offsets: dict[str, int],
    written: dict[str, list[int]],
    done: dict[str, int],
) -> list[int]:
    """Where a chunk begins and ends in the text, and the blocks between.

    A block's own offset is not enough: a PDF without blank lines is a single one,
    and all of its chunks would be on page 1. Chunks take the characters of a block in
    order and change only the white space, so the others are counted, not searched for:
    `written` holds where each one is, and `done` how many are used.
    """
    items = list(dict.fromkeys(items))  # Docling may name a block once for each part
    origins = [offsets[item] for item in items if item not in written]
    letters = [char for char in piece if not char.isspace()]
    left = len(letters)
    for item in items:
        if item not in written:
            continue
        places, start = written[item], done.get(item, 0)
        if item != items[-1]:
            end = len(places)  # another block follows, so this one is finished
        elif all(other in written for other in items):
            end = min(start + left, len(places))
        else:
            # After a table, which has its own white space and may repeat its names.
            most = min(left, len(places) - start)
            mine = [text[place] for place in places[start:start + most]]
            end = start + next((n for n in range(most, 0, -1) if letters[-n:] == mine[:n]), most)
        left -= end - start
        done[item] = end
        if end > start:
            origins += [places[start], places[end - 1]]
    return origins or [offsets[items[0]]]


def _cut(text: str, config: ChunkConfig) -> list[tuple[str, list[int]]]:
    """(text, offsets of what it came from) of each chunk."""
    count = _counter(config.tokenizer)
    doc = DoclingDocument(name="document")
    offsets: dict[str, int] = {}
    # Where the characters are of each block that stands in `text` letter for letter.
    written: dict[str, list[int]] = {}
    tables: dict[str, str] = {}
    headings: list[int] = []
    above: dict[int, int] = {}  # tokens of the headings in force, by level
    list_before: tuple[list[str], int] | None = None

    def add_text(words: str, offset: int) -> None:
        if words:
            offsets[doc.add_text(label=DocItemLabel.TEXT, text=words).self_ref] = offset

    for kind, offset, block in _blocks(text):
        if kind == "table":
            is_cut = count(block) > config.target_tokens
            title, block, list_before = _with_names(block, list_before, is_cut)
            add_text(title, offset)
        if kind == "table" and _is_layout(block):
            names, _, *rows = block.split("\n")
            cells = [cell for row in (names, *rows) for cell in _cells(row) if cell]
            add_text("\n".join(cells), offset)
            continue
        # What the headings in force leave, and a line break for each.
        room = config.target_tokens - sum(above.values()) - 2 * len(above)
        if kind == "table" and _is_too_wide(block, count, room):
            for record in _records(block, count, config.target_tokens // 2):
                add_text(record, offset)
            continue
        if kind == "table":
            item = doc.add_table(data=TableData(num_rows=0, num_cols=0, table_cells=[]))
            tables[item.self_ref] = block
        elif kind == "heading":
            marks, words = _HEADING.fullmatch(block.strip()).groups()
            # Headings are repeated on each chunk, and Docling drops all of them
            # when they do not fit. So a long one is shortened, and written in
            # full once under itself.
            size, level = count(words), len(marks)
            above = {n: tokens for n, tokens in above.items() if n < level}
            most = min(config.target_tokens // 6, config.target_tokens // 3 - sum(above.values()))
            most = max(most, config.target_tokens // 12, 1)
            full = words if size > most else ""
            if full:
                words = next(_parts(words, count, most)) + "…"
                size = count(words)
            above[level] = size
            headings.append(offset)
            item = doc.add_heading(text=words, level=level)
            offsets[item.self_ref] = offset
            add_text(full, offset)
            continue
        else:
            add_text(block, offset)
            places = [n for n, char in enumerate(block, start=offset) if not char.isspace()]
            written[doc.texts[-1].self_ref] = places
            continue
        offsets[item.self_ref] = offset

    chunker = HybridChunker(
        tokenizer=_Tokens(count=count, limit=config.target_tokens),
        serializer_provider=_Provider(tables),
        always_emit_headings=True,
    )
    pieces: list[tuple[str, list[int]]] = []
    done: dict[str, int] = {}
    for chunk in chunker.chunk(doc):
        piece = chunker.contextualize(chunk).strip()
        items = [item.self_ref for item in chunk.meta.doc_items]
        origins = _origins(chunk.text, items, text, offsets, written, done)
        if not piece:
            continue
        # A heading may end the page before. It counts for the first chunk under it.
        while headings and headings[0] <= max(origins):
            origins.append(headings.pop(0))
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


def _from_document(doc: CleanDocument, pages: dict) -> dict:
    """What a chunk copies from its document, whatever part of it the chunk holds."""
    # Offsets describe the whole document; each chunk keeps only its own pages.
    meta = {key: value for key, value in doc.meta.items() if key != "page_offsets"}
    return {
        "doc_id": doc.doc_id,
        "canonical_url": doc.canonical_url,
        "title": doc.title,
        "section_path": doc.section_path,
        "file_type": doc.file_type,
        "page_type": doc.page_type,
        "published": str(doc.meta.get("published") or ""),
        "meta": {**meta, **pages},
    }


def chunk_document(doc: CleanDocument, config: ChunkConfig | None = None) -> list[Chunk]:
    config = config or ChunkConfig()
    if not doc.text.strip():
        return []

    page_offsets = doc.meta.get("page_offsets") or []
    count = _counter(config.tokenizer)
    return [
        Chunk(
            chunk_id=_chunk_id(doc.doc_id, ordinal),
            text=text,
            ordinal=ordinal,
            token_estimate=count(text),
            **_from_document(doc, _page_span(page_offsets, origins)),
        )
        for ordinal, (text, origins) in enumerate(_cut(doc.text, config))
    ]


def relabel(chunks: list[Chunk], doc: CleanDocument) -> list[Chunk]:
    """Chunks cut earlier from the same text, as they would be cut from `doc` now."""
    out = []
    for chunk in chunks:
        pages = {k: chunk.meta[k] for k in ("page_start", "page_end") if k in chunk.meta}
        new_id = _chunk_id(doc.doc_id, chunk.ordinal)
        out.append(replace(chunk, chunk_id=new_id, **_from_document(doc, pages)))
    return out


def chunk_documents(docs: list[CleanDocument], config: ChunkConfig | None = None) -> list[Chunk]:
    out: list[Chunk] = []
    for doc in docs:
        out.extend(chunk_document(doc, config))
    return out
