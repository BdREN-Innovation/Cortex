"""What is recent is asked first. What is past is looked at when that gives no answer."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin

import numpy as np
import pytest

from engine.contracts.documents import Chunk, RawAsset, RawPage
from engine.contracts.jsonio import read_jsonl
from engine.crawler import pipeline, skips, versions
from engine.crawler.fetcher import FetchPolicy
from engine.crawler.pipeline import AssetPolicy, CrawlConfig, SitemapPolicy, crawl_async
from engine.crawler.skips import Skip
from engine.knowledge import rag
from engine.knowledge.documents import ExtractConfig
from engine.knowledge.period import Period
from engine.knowledge.rag import REFUSAL_TEXT, RagConfig
from engine.knowledge.recent_first import Listed, answer_recent_first
from engine.knowledge.retriever import (
    DenseRetriever,
    HybridRetriever,
    SparseRetriever,
    load_retriever,
)
from engine.knowledge.store import NumpyStore, QdrantStore
from engine.knowledge.updater import live_dir, update_index

TODAY = date(2026, 12, 25)
HOST = "https://site.test"


def chunk(id: str, text: str, published: str = "", **more) -> Chunk:
    return Chunk(
        chunk_id=id, doc_id=id, text=text, ordinal=0, canonical_url=f"{HOST}/{id}", title=id,
        university_id="site", published=published, **more,
    )


FEES = chunk("fees", "The tuition fee is 5000 taka for each semester.")
NEW = chunk("new", "Exam schedule: the final exam starts on 3 January.", "2026-12-20")
OLD = chunk("old", "Hall booking: the hall was booked for the convocation.", "2026-03-12")


def retriever(*chunks):
    return SparseRetriever(list(chunks), university_id="site", english_search=True)


def ask(question, *chunks, **more):
    config = more.pop("config", RagConfig(provider="extractive", min_coverage=0.5))
    return answer_recent_first(question, retriever(*chunks), config, today=TODAY, **more)


# ── which part is searched ─────────────────────────────────────────────────
def test_a_recent_answer_is_given_without_looking_back():
    twin = chunk("twin", NEW.text + " Exam schedule exam schedule.", "2025-12-20")
    result = ask("When is the exam schedule?", FEES, NEW, twin)
    assert [c.doc_id for c in result.citations] == ["new"] and not result.from_past
    assert "twin" not in result.retrieved_chunk_ids


def test_the_past_answers_when_nothing_recent_does_and_says_so():
    result = ask("Who booked the hall?", FEES, NEW, OLD)
    assert not result.refused and result.from_past
    assert [(c.doc_id, c.published) for c in result.citations] == [("old", "2026-03-12")]


def test_the_line_falls_by_the_day_of_the_question():
    period = Period(date(2026, 11, 24))
    assert period.holds("2026-11-24") and not period.holds("2026-11-23") and period.holds("")
    past = Period(date(2026, 11, 24), past=True)
    assert past.holds("2026-11-23") and not past.holds("2026-11-24") and not past.holds("")


@pytest.mark.parametrize("year", ["2025", "২০২৫"])
def test_a_question_about_an_earlier_year_searches_everything_at_once(year):
    before = chunk("before", "Exam schedule of 2025: the exam starts in June. ২০২৫", "2025-05-02")
    result = ask(f"exam schedule {year}", NEW, before)
    assert result.citations[0].doc_id == "before" and result.from_past
    assert not ask("exam schedule 2026", NEW, before).from_past


def test_with_no_limit_all_is_searched_at_once():
    config = RagConfig(provider="extractive", min_coverage=0.5, recent_days=0)
    assert not ask("Who booked the hall?", FEES, OLD, config=config).refused


@pytest.fixture
def model(monkeypatch):
    """A model that answers only from passages that hold the word it is told."""
    calls = []

    def generate(*, context, used, **_):
        calls.append(context)
        known = "midterm" in context
        return ("In March [1]." if known else REFUSAL_TEXT), {"total_tokens": 10}

    monkeypatch.setattr(rag, "_generate", generate)
    return calls


def test_the_past_is_tried_when_the_model_finds_the_recent_no_help(model):
    config = RagConfig(provider="openai-compatible", model="m")
    midterm = chunk("midterm", "The midterm exam is in March.", "2026-02-01")
    result = ask("When is the exam?", NEW, midterm, config=config)
    assert result.text == "In March [1]." and result.from_past
    assert len(model) == 2 and "midterm" not in model[0]
    assert "(posted 2026-02-01)" in model[1]
    assert result.usage == {"total_tokens": 20}
    assert result.retrieved_chunk_ids == ["midterm", "new"]


def test_an_index_without_dates_costs_one_call(model):
    config = RagConfig(provider="openai-compatible", model="m")
    assert ask("What is the tuition fee?", FEES, config=config).refused
    assert len(model) == 1


class Meaning:
    """An embedder: a text about halls points one way, any other text another."""

    name, dimensions = "fake", 2

    def embed(self, texts):
        return np.array([[1.0, 0.0] if "hall" in t.lower() else [0.0, 1.0] for t in texts])


def hybrid(*chunks):
    store = NumpyStore()
    store.add(list(chunks), Meaning().embed([c.text for c in chunks]))
    return HybridRetriever(
        DenseRetriever(store, Meaning(), university_id="site"), retriever(*chunks)
    )


def test_a_store_searched_before_still_keeps_to_the_period():
    store = NumpyStore()
    store.add([OLD, NEW, FEES], Meaning().embed([OLD.text, NEW.text, FEES.text]))
    hall = np.array([1.0, 0.0])
    recent, past = Period(date(2026, 11, 24)), Period(date(2026, 11, 24), past=True)
    assert [c.chunk_id for c, _ in store.search(hall, 1)] == ["old"]
    assert {c.chunk_id for c, _ in store.search(hall, 5, recent)} == {"new", "fees"}
    assert [(c.chunk_id, s) for c, s in store.search(hall, 5, past)] == [("old", 1.0)]
    assert [c.chunk_id for c, _ in store.search(np.array([0.0, 1.0]), 1, past)] == ["old"]


def test_a_hybrid_index_is_asked_for_the_recent_first(model):
    config = RagConfig(provider="openai-compatible", model="m")
    midterm = chunk("midterm", "The midterm exam is in March.", "2026-02-01")
    result = answer_recent_first("When is the exam?", hybrid(NEW, midterm), config, today=TODAY)
    assert result.from_past and len(model) == 2 and "midterm" not in model[0]


def test_without_a_model_a_hybrid_index_searches_everything():
    # What is found by meaning always counts, so the past would never get its turn.
    config = RagConfig(provider="extractive", min_coverage=0.5)
    index = hybrid(FEES, NEW, OLD)
    result = answer_recent_first("Who booked the hall?", index, config, today=TODAY)
    assert result.citations[0].doc_id == "old" and result.from_past


@pytest.mark.parametrize("translation", ["exam কবে", ""])  # "": the model could not do it
def test_a_question_asked_twice_is_translated_once(model, monkeypatch, translation):
    asked = []
    monkeypatch.setattr(rag, "_in_other_language", lambda q, m: asked.append(q) or translation)
    config = RagConfig(provider="openai-compatible", model="m", translate=True)
    midterm = chunk("midterm", "The midterm exam is in March.", "2026-02-01")
    assert ask("When is the exam?", NEW, midterm, config=config).from_past
    assert len(model) == 2 and asked == ["When is the exam?"]


# ── items known by title only ──────────────────────────────────────────────
def listing(id, title, published="2025-01-01", tried=False):
    meta = {"url": f"{HOST}/{id}", "parent_url": HOST, "tried": tried}
    item = chunk(id, title, published, meta=meta)
    item.title = title
    return item


def test_a_refusal_names_older_items_and_the_newest_first():
    items = [listing("a", "Convocation notice", "2024-01-01"), listing("b", "Convocation notice")]
    items.append(listing("c", "Bus schedule"))
    result = ask("convocation notice", FEES, listed=Listed(items, "site"))
    assert result.refused and [c.doc_id for c in result.related] == ["b", "a"]


def test_an_older_item_is_found_by_its_title_in_the_other_language(model, monkeypatch):
    monkeypatch.setattr(rag, "_in_other_language", lambda q, m: "bus schedule notice")
    config = RagConfig(provider="openai-compatible", model="m", translate=True)
    listed = Listed([listing("a", "Bus Schedule Notice"), listing("b", "Hall fee")], "site")
    result = ask(" বাসের সময়সূচি বিজ্ঞপ্তি ", FEES, config=config, listed=listed)
    assert result.refused and [c.doc_id for c in result.related] == ["a"]


def test_only_a_title_about_most_of_the_question_is_fetched():
    fetched = []

    def fetch(items):
        fetched.append(items)
        return None, listed

    listed = Listed([listing("a", "Admission circular")], "site")
    ask("What is the admission deadline?", FEES, listed=listed, fetch=fetch)
    assert not fetched
    ask("the admission circular", FEES, listed=listed, fetch=fetch)
    assert [item.doc_id for item in fetched[0]] == ["a"]


def test_an_item_that_was_tried_is_not_fetched_again():
    listed = Listed([listing("a", "Admission circular", tried=True)], "site")
    result = ask("admission circular", FEES, listed=listed, fetch=pytest.fail)
    assert [c.doc_id for c in result.related] == ["a"]


# ── stores ─────────────────────────────────────────────────────────────────
def _filled(store):
    store.add([FEES, NEW, OLD], np.eye(3, dtype=np.float32))
    return store


def _found(store, period):
    return {hit.chunk_id for hit, _ in store.search(np.ones(3, dtype=np.float32), 3, period)}


@pytest.mark.parametrize("backend", ["numpy", "qdrant"])
def test_both_stores_search_one_period(backend, monkeypatch):
    if backend == "numpy":
        store = _filled(NumpyStore())
    else:
        import qdrant_client

        client = qdrant_client.QdrantClient(":memory:")
        monkeypatch.setattr(qdrant_client, "QdrantClient", lambda **_: client)
        monkeypatch.setenv("QDRANT_URL", "http://qdrant.test")
        store = _filled(QdrantStore("c", 3))
        store._dated = True  # the in-memory client keeps no list of indexed fields
    recent = Period(date(2026, 11, 24))
    assert _found(store, None) == {"fees", "new", "old"}
    assert _found(store, recent) == {"fees", "new"}
    assert _found(store, Period(recent.since, past=True)) == {"old"}
    if backend == "qdrant":
        store._dated = False
        assert _found(store, recent) == {"fees", "new", "old"}
        assert _found(store, Period(recent.since, past=True)) == set()


# ── from the crawl to the answer ───────────────────────────────────────────
def _ago(days):
    return (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()


def _page(title, text, rest=""):
    return f"<html><head><title>{title}</title></head><body><p>{text}</p>{rest}</body></html>"


class Site:
    def __init__(self):
        self.pages, self.asked, self.moved = {}, [], {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def fetch_many(self, urls):
        self.asked += [url.removeprefix(HOST) for url in urls]
        urls = [urljoin(HOST, self.moved.get(url.removeprefix(HOST), url)) for url in urls]
        return [
            RawPage(url=url, status=200, html=self.pages.get(path, "<p>Elsewhere</p>"))
            if (path := url.removeprefix(HOST)) in self.pages or "other.test" in url
            else Skip(url=url, reason=skips.HTTP_4XX, status=404)
            for url in urls
        ]

    async def fetch_asset(self, url):
        self.asked.append(url.removeprefix(HOST))
        return RawAsset(url=url, status=200, content=b"%PDF x", content_type="application/pdf")


def _row(href, title, days):
    return f"<tr><td>{title}</td><td>{_ago(days)}</td><td><a href='{href}'>View</a></td></tr>"


LONG = "This text is long enough to be kept as a page of the university site. " * 4


@pytest.fixture
def site(monkeypatch):
    fake = Site()
    monkeypatch.setattr(pipeline, "Fetcher", lambda policy: fake)
    rows = _row("/news/1", "Robotics club wins", 3) + _row("/news/2", "Convocation gown", 200)
    rows += _row("/news/3", "Passport NOC of Rahim Uddin", 300)
    rows += _row("/files/hall.pdf", "Hall seat allotment", 100)
    rows += _row("/news/gone", "Lost item", 400)
    menu = "<a href='/files/menu.pdf'>Prospectus</a>"
    fake.pages = {
        "/": _page("Home", LONG, f"<a href='/notices'>Notices</a>{menu}"),
        "/notices": _page("Notices", LONG, f"<table>{rows}</table><a href='/notices?page=2'>2</a>"),
        "/notices?page=2": _page("Notices", LONG),
        "/news/1": _page("Robotics", f"The robotics club won a prize. {LONG}"),
        "/news/2": _page(
            "Gown", f"Collect the convocation gown from room 12. {LONG}",
            f"<a href='/files/gown.pdf'>Form</a>{menu}",
        ),
    }
    return fake


CONFIG = dict(
    site="site", seeds=[HOST + "/"], max_depth=5, max_pages=50,
    fetch=FetchPolicy(delay_seconds=1.0, concurrency=1), assets=AssetPolicy(max_documents=50),
    sitemap=SitemapPolicy(enabled=False),
)


def _crawl(root, run_id, **more):
    return asyncio.run(crawl_async(CrawlConfig(**CONFIG), root, run_id, **more))


def _backdate(run_dir, hours):
    path = run_dir / "manifest.json"
    manifest = json.loads(path.read_text())
    started = datetime.fromisoformat(manifest["started_at"]) - timedelta(hours=hours)
    path.write_text(json.dumps({**manifest, "started_at": started.isoformat()}))


def _index(root):
    update_index(
        {"site": "site", "retrieval_mode": "sparse", "english_search": True},
        ExtractConfig(min_text_chars=50), root,
    )
    return live_dir(root, "site")


def _listed(live):
    return {
        item.canonical_url.removeprefix(HOST): item
        for item in read_jsonl(live / "listed.jsonl", factory=Chunk.from_dict)
    }


def test_an_old_item_is_listed_then_fetched_for_a_question_and_kept(site, tmp_path, monkeypatch):
    # The list of notices is a recent page and holds the title, but not the answer.
    monkeypatch.setattr(
        rag, "_generate",
        lambda *, context, **_: (
            "Yes [1]." if "room 12" in context or "won a prize" in context else REFUSAL_TEXT, {}
        ),
    )
    _crawl(tmp_path, "site-1")
    live = _index(tmp_path)
    listed = _listed(live)
    # Not the one that names a person's passport clearance.
    assert set(listed) == {"/news/2", "/files/hall.pdf", "/news/gone"}
    assert listed["/news/2"].title.startswith("Convocation gown")
    assert listed["/news/2"].published == _ago(200)
    assert "/news/2" not in site.asked
    site.asked.clear()

    def fetch(items):
        only = {item.meta["url"]: item.meta["parent_url"] for item in items}
        _crawl(tmp_path, "site-2", only=only)
        _index(tmp_path)
        return load_retriever(live), Listed.beside(live, "site")

    def question(text):
        return answer_recent_first(
            text, load_retriever(live), RagConfig(provider="openai-compatible", model="m"),
            listed=Listed.beside(live, "site"), fetch=fetch,
        )

    assert not question("robotics club prize").from_past and not site.asked
    result = question("Where to collect the convocation gown?")
    assert not result.refused and result.from_past
    assert result.citations[0].published == _ago(200)
    # The item and its attachment, not the file that is in every menu.
    assert site.asked == ["/news/2", "/files/gown.pdf"]
    rows = [json.loads(x) for x in (tmp_path / "sites/site/site-2/pages.jsonl").open()]
    assert {row["meta"]["published"] for row in rows} == {_ago(200)}
    assert "/news/2" not in _listed(live)

    site.asked.clear()
    assert question("Where to collect the convocation gown?").from_past and not site.asked


def test_a_file_is_fetched_by_itself_and_what_is_gone_is_forgotten_in_time(site, tmp_path):
    _crawl(tmp_path, "site-1")
    site.asked.clear()
    only = {f"{HOST}/files/hall.pdf": f"{HOST}/notices", f"{HOST}/news/gone": f"{HOST}/notices"}
    run_dir = _crawl(tmp_path, "site-2", only=only)
    assert sorted(site.asked) == ["/files/hall.pdf", "/news/gone"]
    row = json.loads((run_dir / "pages.jsonl").read_text())
    assert row["parent_url"] == f"{HOST}/notices" and row["meta"]["published"] == _ago(100)
    left = versions.left_out(tmp_path / "sites" / "site")
    assert left[f"{HOST}/files/hall.pdf"]["tried"]
    # Not found once may be a passing fault: it waits a day. Twice, and it is gone.
    assert left[f"{HOST}/news/gone"]["not_before"] > datetime.now(timezone.utc).isoformat()
    _backdate(run_dir, hours=2)
    _crawl(tmp_path, "site-3", only={f"{HOST}/news/gone": f"{HOST}/notices"})
    # The next full crawl still sees the links, and changes neither.
    _crawl(tmp_path, "site-4")
    left = versions.left_out(tmp_path / "sites" / "site")
    assert left[f"{HOST}/files/hall.pdf"]["tried"] and f"{HOST}/news/gone" not in left


def test_other_indexes_have_no_list(tmp_path):
    assert Listed.beside(tmp_path, "site") is None


def _posted(run_dir):
    rows = [json.loads(line) for line in (run_dir / "pages.jsonl").open()]
    return {row["url"].removeprefix(HOST): row["meta"]["published"] for row in rows}


OLD_ITEM = {f"{HOST}/news/2": f"{HOST}/notices"}


def test_an_attachment_keeps_its_date_when_it_is_looked_at_again(site, tmp_path):
    _crawl(tmp_path, "site-1")
    assert _posted(_crawl(tmp_path, "site-2", only=OLD_ITEM))["/files/gown.pdf"] == _ago(200)
    assert _posted(_crawl(tmp_path, "site-3"))["/files/gown.pdf"] == _ago(200)


def test_a_date_found_later_reaches_an_item_captured_without_one(site, tmp_path):
    # The home page links it first, and shows no date.
    site.pages["/"] = site.pages["/"].replace("<a ", "<a href='/news/2'>Gown</a><a ", 1)
    _crawl(tmp_path, "site-1")
    live = _index(tmp_path)
    assert "/news/2" in site.asked
    _crawl(tmp_path, "site-2")
    _index(tmp_path)
    with_date = {
        c.canonical_url.removeprefix(HOST): c.published
        for c in load_retriever(live)._chunks
    }
    assert with_date["/news/2"] == _ago(200) and with_date["/notices"] == ""


def test_an_item_whose_canonical_tag_is_an_ordinary_address_keeps_its_date(site, tmp_path):
    tag = f"<head><link rel='canonical' href='{HOST}/gown'>"
    site.pages["/news/2"] = site.pages["/news/2"].replace("<head>", tag)
    _crawl(tmp_path, "site-1")
    assert _posted(_crawl(tmp_path, "site-2", only=OLD_ITEM))["/news/2"] == _ago(200)
    live = _index(tmp_path)
    assert "/news/2" not in _listed(live)


@pytest.mark.parametrize("target", ["/", "/news/2-gown", "https://other.test/x"])
def test_an_item_that_leads_elsewhere_is_asked_for_once(site, tmp_path, target):
    _crawl(tmp_path, "site-1")
    site.moved["/news/2"] = target
    site.pages["/news/2-gown"] = site.pages["/news/2"]
    run_dir = _crawl(tmp_path, "site-2", only=OLD_ITEM)
    assert f"{HOST}/news/2" not in versions.left_out(tmp_path / "sites" / "site")
    posted = _posted(run_dir)
    assert posted.get("/", "") == ""  # the home page is not old
    assert posted.get("/news/2-gown", _ago(200)) == _ago(200)


def test_a_new_notice_beside_an_old_item_is_still_new_to_a_quick_crawl(site, tmp_path):
    _crawl(tmp_path, "site-1")
    site.pages["/news/9"] = _page("Nine", LONG)
    link = "<a href='/news/9'>Nine</a>"
    site.pages["/news/2"] = site.pages["/news/2"].replace("</body>", link + "</body>")
    site.pages["/notices"] = site.pages["/notices"].replace("<table>", "<table>" + _row(
        "/news/9", "Nine", 0
    ))
    _crawl(tmp_path, "site-2", only=OLD_ITEM)
    site.asked.clear()
    config = CrawlConfig(**{**CONFIG, "seeds": [HOST + "/notices"]})
    asyncio.run(crawl_async(config, tmp_path, "site-3", quick=True))
    assert "/news/9" in site.asked


def test_menu_files_never_captured_do_not_crowd_out_the_attachment(site, tmp_path):
    menu = "".join(f"<a href='/files/m{n}.pdf'>M{n}</a>" for n in range(6))
    for path in ("/", "/news/2"):
        site.pages[path] = site.pages[path].replace("</p>", "</p>" + menu, 1)
    config = CrawlConfig(**{**CONFIG, "assets": AssetPolicy(max_documents=1)})
    asyncio.run(crawl_async(config, tmp_path, "site-1"))
    site.asked.clear()
    _crawl(tmp_path, "site-2", only=OLD_ITEM)
    assert site.asked == ["/news/2", "/files/gown.pdf"]


@pytest.mark.parametrize("named_by", ["address", "heading", "link", "alias"])
def test_a_clearance_notice_is_not_listed_however_it_was_named(site, tmp_path, named_by):
    row = _row("/news/8", "Rahim Uddin, Assistant Professor", 90)
    site.pages["/notices"] = site.pages["/notices"].replace("<table>", "<table>" + row)
    if named_by == "alias":
        site.pages["/news/8"] = _page("No Objection Certificate", f"Passport NOC. {LONG}").replace(
            "<head>", f"<head><link rel='canonical' href='{HOST}/news/rahim-8'>"
        )
    elif named_by == "link":
        extra = "<p><a href='/news/8'>Passport NOC</a></p></body>"
        site.pages["/"] = site.pages["/"].replace("</body>", extra)
    else:
        path = "/notices/noc" if named_by == "address" else "/lists/7"
        title = "List" if named_by == "address" else "NOC"
        site.pages[path] = _page(title, LONG, f"<table>{row}</table>")
        site.pages["/"] = site.pages["/"].replace("<a ", f"<a href='{path}'>More</a><a ", 1)
    _crawl(tmp_path, "site-1")
    if named_by == "alias":
        _crawl(tmp_path, "site-2", only={f"{HOST}/news/8": f"{HOST}/notices"})
    assert "Rahim" not in (_index(tmp_path) / "listed.jsonl").read_text()


def test_what_is_found_private_is_not_named_in_the_same_answer():
    listed = Listed([listing("a", "Office order Rahim")], "site")
    result = ask("office order rahim", FEES, listed=listed, fetch=lambda _: (None, None))
    assert result.refused and not result.related


def test_the_same_text_on_a_standing_page_is_never_past(site, tmp_path):
    text = f"The admission fee is 900 taka. {LONG}"
    site.pages["/admission/fees-of-this-year"] = _page("Fees", text)
    site.pages["/news/1"] = _page("Fees", text)
    more = "<a href='/admission/fees-of-this-year'>Fees</a></body>"
    site.pages["/"] = site.pages["/"].replace("</body>", more)
    _crawl(tmp_path, "site-1")
    chunks = [c for c in load_retriever(_index(tmp_path))._chunks if "900 taka" in c.text]
    assert chunks and not any(c.published for c in chunks)


def test_bangla_titles_match_by_whole_words():
    items = [listing("a", "ভর্তি পরীক্ষার ফলাফল প্রকাশ")]
    items.append(listing("b", "হলের সিট বরাদ্দ সংক্রান্ত নোটিশ"))
    listed = Listed(items, "site")
    assert [i.doc_id for i in listed.matching("ভর্তির ফলাফল কবে?")] == ["a"]
    assert not listed.matching("কবে?")


def test_without_a_model_or_a_minimum_the_best_match_wins_whatever_its_age():
    result = ask("Who booked the hall for the exam?", NEW, OLD, config=RagConfig())
    assert result.citations[0].doc_id == "old" and result.from_past


def test_only_the_passages_an_answer_names_decide_its_age(monkeypatch):
    monkeypatch.setattr(rag, "_generate", lambda **_: ("In January [1].", {}))
    twin = chunk("twin", "Exam schedule.", "2025-12-20")
    config = RagConfig(provider="gemini", model="m")
    result = ask("exam schedule final 2025-26", NEW, twin, config=config)
    assert len(result.citations) == 2 and result.citations[0].doc_id == "new"
    assert not result.from_past
