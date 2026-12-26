"""Answer from what is recent, and look further back only when that fails.

    1. standing pages, and notices, news and events of the last `recent_days`
    2. older items that are in the index
    3. older items known by title only: the best matches are fetched, then asked

A step is taken when the one before gave no answer: nothing matched, or the model
said that what did match does not answer the question. The question need not
mention a date. One that names an earlier year searches 1 and 2 together.

TEAM B OWNS THIS FILE.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from engine.contracts.answers import Answer, Citation
from engine.contracts.documents import Chunk
from engine.contracts.jsonio import read_jsonl
from engine.contracts.retrieval import Retriever
from engine.knowledge.graph_answers import GraphAnswers
from engine.knowledge.period import Period, looking_in
from engine.knowledge.rag import RagConfig, answer
from engine.knowledge.store import LISTED
from engine.knowledge.words import QUESTION_WORDS, stem

log = logging.getLogger(__name__)

# A title must hold more than this share of the question's words to be worth a
# download, so that "admission fee" does not fetch every admission notice.
MIN_TITLE = 0.5
# Items fetched for one question, and named in a refusal.
FETCH_AT_ONCE = 2
RELATED = 3

# Given items to fetch, returns a retriever that can find them, or None if nothing
# came, and the list as it is now.
Fetch = Callable[[list[Chunk]], "tuple[Retriever | None, Listed | None]"]

# Whole words, Bangla vowel signs included, which \w is not.
_WORD = re.compile(r"[\w\u0981-\u0983\u09bc-\u09cd\u09d7]+")
_BANGLA = re.compile(r"[\u0980-\u09ff]")
_BANGLA_QUESTION_WORDS = frozenset(
    unicodedata.normalize("NFC", word)
    for word in (
        "কবে কি কী কে কার কাকে কোথায় কোন কত কেন কখন কিভাবে কীভাবে এর এই ও এবং জন্য থেকে "
        "আছে হবে হয় হয়েছে করা করতে যাবে পারি আমি আমার বিশ্ববিদ্যালয় বিশ্ববিদ্যালয়ের "
        "চুয়েট চুয়েটের"
    ).split()
)


class Listed:
    """The older items of a site that were never downloaded, searched by title."""

    def __init__(self, items: list[Chunk], university_id: str):
        self._items = [
            (item, _words(item.title)) for item in items if item.university_id == university_id
        ]
        self._ignored = QUESTION_WORDS | _BANGLA_QUESTION_WORDS | {university_id}

    @classmethod
    def beside(cls, index: str | Path, university_id: str) -> "Listed | None":
        """The list kept with a live index. Other indexes have none."""
        path = Path(index) / LISTED
        if not path.is_file():
            return None
        return cls(list(read_jsonl(path, factory=Chunk.from_dict)), university_id)

    def matching(self, question: str) -> list[Chunk]:
        """Best first; of equally good titles the newest."""
        asked = _words(question) - self._ignored
        if not asked:
            return []
        good = []
        for item, title in self._items:
            share = sum(_is_in(word, title) for word in asked) / len(asked)
            if share > MIN_TITLE:
                good.append((share, item.published, item.chunk_id, item))
        return [item for *_, item in sorted(good, key=lambda row: row[:3], reverse=True)]


def _words(text: str) -> set[str]:
    text = _digits(unicodedata.normalize("NFC", text)).lower()
    return {stem(word) for word in _WORD.findall(text)}


def _is_in(word: str, title: set[str]) -> bool:
    if word in title:
        return True
    # Bangla puts endings on a word: ভর্তি, ভর্তির.
    return bool(_BANGLA.match(word)) and any(
        min(len(word), len(other)) >= 4 and (word.startswith(other) or other.startswith(word))
        for other in title
    )


def _can_be_asked_for(item: Chunk, now: str) -> bool:
    return not item.meta.get("tried") and str(item.meta.get("not_before") or "") <= now


def _is_old(result: Answer, past: Period) -> bool:
    """Does the answer rest on a past item? Some models cite all that they were shown."""
    named = {int(number) for number in re.findall(r"\[(\d+)\]", result.text)}
    cited = [c for n, c in enumerate(result.citations, start=1) if n in named]
    return any(past.holds(c.published) for c in cited or result.citations)


def _names_earlier_year(question: str, since: date) -> bool:
    years = re.findall(r"(?<!\d)(?:19|20)\d\d(?!\d)", _digits(question))
    return any(int(year) < since.year for year in years)


def _digits(text: str) -> str:
    """The text with Bangla digits written as 0-9."""
    return "".join(str(int(c)) if c.isdecimal() else c for c in text)


def _mention(item: Chunk) -> Citation:
    return Citation(
        doc_id=item.doc_id,
        chunk_id=item.chunk_id,
        canonical_url=item.canonical_url,
        title=item.title,
        published=item.published,
    )


def _add_up(before: dict, after: dict) -> dict:
    """Token counts of two model calls together."""
    total = {**before, **after}
    for key in before.keys() & after.keys():
        if isinstance(before[key], (int, float)) and isinstance(after[key], (int, float)):
            total[key] = before[key] + after[key]
    return total


def answer_recent_first(
    question: str,
    retriever: Retriever | None,
    config: RagConfig | None = None,
    graph: GraphAnswers | None = None,
    listed: Listed | None = None,
    fetch: Fetch | None = None,
    today: date | None = None,
) -> Answer:
    """`rag.answer`, tried on what is recent and then on what is past."""

    config = config or RagConfig()
    if retriever is None or not config.recent_days or not (question or "").strip():
        return answer(question, retriever, config, graph=graph)

    started = time.monotonic()
    today = today or datetime.now(timezone.utc).date()
    since = today - timedelta(days=config.recent_days)
    recent, past = Period(since), Period(since, past=True)
    searches: list[list[str]] = []
    usage: dict = {}

    def ask(source: Retriever, period: Period | None, graph: GraphAnswers | None = None) -> Answer:
        nonlocal usage
        with looking_in(period):
            result = answer(question, source, config, graph=graph)
        searches.append(result.retrieved_chunk_ids)
        usage = _add_up(usage, result.usage)
        return result

    # Without a model or a minimum, one shared word counts as an answer, and the
    # past would never get its turn.
    never_refuses = (config.provider or "extractive") == "extractive" and not config.min_coverage
    everything = never_refuses or _names_earlier_year(question, since)
    result = ask(retriever, None if everything else recent, graph)
    if result.refused and not everything:
        log.info("nothing recent answers %r, looking further back", question)
        result = ask(retriever, past)

    if result.refused and listed:
        items = listed.matching(question)
        now = datetime.now(timezone.utc).isoformat()
        wanted = [item for item in items if _can_be_asked_for(item, now)][:FETCH_AT_ONCE]
        if wanted and fetch:
            fresh, listed = fetch(wanted)
            items = listed.matching(question) if listed else []
            if fresh:
                dated = all(item.published for item in wanted)
                result = ask(fresh, past if dated else None)
        if result.refused:
            result.related = [_mention(item) for item in items[:RELATED]]

    if not result.refused:
        searches.insert(0, searches.pop())  # what gave the answer counts first
    return replace(
        result,
        retrieved_chunk_ids=list(dict.fromkeys(id for ids in searches for id in ids)),
        usage=usage,
        latency_ms=int((time.monotonic() - started) * 1000),
        from_past=not result.refused and _is_old(result, past),
    )
