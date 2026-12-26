"""The live index follows the crawls, and does no more work than a change needs."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from engine.contracts.documents import Chunk, content_hash
from engine.contracts.jsonio import read_json, read_jsonl
from engine.crawler import versions
from engine.knowledge import private, retriever, store, updater
from engine.knowledge.chunking import TokenizerUnavailable
from engine.knowledge.documents import ExtractConfig
from engine.knowledge.retriever import load_retriever
from engine.knowledge.updater import update_index

SITE = "uni"
BASE = "https://uni.test"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class FakeEmbedder:
    name = "fake"
    dimensions = 16
    asked: list[str] = []
    fail_after = 10**9

    def embed(self, texts):
        if len(self.asked) + len(texts) > self.fail_after:
            raise RuntimeError("rate limit")
        self.asked.extend(texts)
        rows = []
        for text in texts:
            row = np.zeros(16, dtype=np.float32)
            for word in text.lower().split():
                row[hashlib.sha256(word.strip(".,").encode()).digest()[0] % 16] += 1
            rows.append(row / np.linalg.norm(row))
        return np.array(rows, dtype=np.float32)


@pytest.fixture(autouse=True)
def embedder(monkeypatch):
    fake = FakeEmbedder()
    fake.asked = []
    for module in (updater, retriever):
        monkeypatch.setattr(module, "build_embedder", lambda **_: fake)
    monkeypatch.delenv("RETRIEVAL_MODE", raising=False)
    monkeypatch.delenv("RETRIEVAL_CORPUS_PATH", raising=False)
    return fake


@pytest.fixture
def qdrant(monkeypatch):
    """A real Qdrant, in memory, shared by everything that connects."""
    import qdrant_client

    client = qdrant_client.QdrantClient(":memory:")
    monkeypatch.setattr(qdrant_client, "QdrantClient", lambda **_: client)
    monkeypatch.setenv("QDRANT_URL", "http://qdrant.test")
    return client


def page(topic: str, extra: str = "") -> str:
    return f"{topic} is described here in some detail for the students. " * 6 + extra


class Crawls:
    """Writes runs the way the crawler does, one day apart."""

    def __init__(self, data: Path):
        self.data, self.count = data, 0

    def run(self, pages: dict[str, str], gone=(), failed=(), files=None, hours=24, links=None):
        run_id = f"uni-{self.count:03d}"
        run_dir = self.data / "sites" / SITE / run_id
        known = versions.latest(run_dir.parent)
        at = (START + timedelta(hours=hours * self.count)).isoformat()
        self.count += 1
        rows = []
        said = {}  # What the first page says about the files it links to.
        links = links or {}
        for path, text in pages.items():
            html = f"<html><head><title>{path}</title></head><body><p>{text}</p></body></html>"
            name = f"raw/{hashlib.md5(path.encode()).hexdigest()}.html"
            rows.append((path, name, html.encode(), "text/html", versions.fingerprint(html), {}))
        for path, (content, label) in (files or {}).items():
            digest = hashlib.sha256(content).hexdigest()
            rows.append((path, f"docs{path}", content, "application/pdf", digest, {}))
            if label:
                said[BASE + path] = label
        with (run_dir_file(run_dir, "pages.jsonl")).open("w") as out:
            for path, name, content, kind, print_, meta in rows:
                run_dir_file(run_dir, name).write_bytes(content)
                meta = {**meta, "elapsed_ms": self.count}
                linked = list(links.get(path, []))
                if path == next(iter(pages), None):
                    meta["document_labels"] = said
                    linked += said
                if not name.startswith("docs"):
                    meta["heading"] = path
                versions.stamp(meta, print_, known.get(BASE + path), run_id, at)
                row = {
                    "page_id": path, "url": BASE + path, "canonical_url": BASE + path,
                    "status": 200, "content_type": kind, "content_path": name,
                    "fetched_at": at, "meta": meta,
                    "document_links": linked,
                }
                out.write(json.dumps(row) + "\n")
        skips = [{"url": BASE + p, "reason": "http_4xx", "status": 404} for p in gone]
        skips += [{"url": BASE + p, "reason": "fetch_failed", "status": 0} for p in failed]
        run_dir_file(run_dir, "skipped_pages.jsonl").write_text(
            "".join(json.dumps(skip) + "\n" for skip in skips)
        )
        run_dir_file(run_dir, "manifest.json").write_text(json.dumps({"started_at": at}))
        return run_dir


def run_dir_file(run_dir: Path, name: str) -> Path:
    path = run_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def crawls(tmp_path):
    return Crawls(tmp_path)


@pytest.fixture
def update(tmp_path):
    def call(settings=None, **kwargs):
        base = {"site": SITE, "backend": "numpy", "embedding_provider": "fake"}
        extract = kwargs.pop("extract", ExtractConfig(min_text_chars=50))
        return update_index({**base, **(settings or {})}, extract, tmp_path, **kwargs)

    return call


@pytest.fixture
def live(tmp_path):
    return tmp_path / "index" / SITE / "live"


def ask(live: Path, question: str, top_k: int = 1) -> list[str]:
    return [hit.text for hit in load_retriever(live).retrieve(question, top_k)]


def texts(live: Path) -> str:
    return " ".join(
        c.text for c in read_jsonl(store.resolve_index(live) / "chunks.jsonl", Chunk.from_dict)
    )


FEES, EXAMS, BUS = page("Tuition"), page("Examination"), page("Transport")


# ── following changes ──────────────────────────────────────────────────────
def test_only_what_changed_is_read_and_embedded(crawls, update, live, embedder, monkeypatch):
    crawls.run({"/fees": FEES, "/exams": EXAMS})
    first = update()
    assert (len(first.new), first.embedded) == (2, 2)
    assert "Tuition" in ask(live, "Tuition")[0]

    embedder.asked.clear()
    read = []
    real = updater._read
    monkeypatch.setattr(updater, "_read", lambda *a: read.append(a[1].url) or real(*a))
    crawls.run({"/fees": page("Tuition", "It went up."), "/exams": EXAMS, "/bus": BUS})
    second = update()

    assert second.changed == [f"{BASE}/fees"] and second.new == [f"{BASE}/bus"]
    assert sorted(read) == [f"{BASE}/bus", f"{BASE}/fees"]
    assert len(embedder.asked) == 2
    assert "It went up" in texts(live) and "Examination" in texts(live)


def test_nothing_happens_when_nothing_changed(crawls, update, live, embedder):
    crawls.run({"/fees": FEES})
    generation = update().generation
    embedder.asked.clear()
    crawls.run({"/fees": FEES})
    assert update().generation == generation
    assert embedder.asked == []
    # The next real change must not pay again for the page that stayed the same.
    crawls.run({"/fees": FEES, "/bus": BUS})
    update()
    assert len(embedder.asked) == 1


def test_a_quick_crawl_does_not_shrink_the_index(crawls, update, live):
    crawls.run({"/fees": FEES, "/exams": EXAMS})
    update()
    crawls.run({"/bus": BUS})
    assert update().removed == []
    assert all(word in texts(live) for word in ("Tuition", "Examination", "Transport"))


def test_a_passage_says_which_version_it_came_from(crawls, update, live):
    crawls.run({"/fees": FEES})
    crawls.run({"/fees": page("Tuition", "New.")})
    crawls.run({"/fees": page("Tuition", "New.")})
    update()
    (chunk,) = read_jsonl(store.resolve_index(live) / "chunks.jsonl", Chunk.from_dict)
    assert chunk.meta["version"] == 2
    assert chunk.meta["version_run_id"] == "uni-001"
    assert chunk.meta["version_date"].startswith("2026-01-02")


def test_identical_pages_are_indexed_once_and_the_other_steps_in(crawls, update, live):
    crawls.run({"/a": FEES, "/a/copy": FEES})
    assert update().documents == 1
    crawls.run({"/a/copy": FEES}, gone=["/a"])
    crawls.run({"/a/copy": FEES}, gone=["/a"])
    after = update()
    assert (after.new, after.removed) == ([f"{BASE}/a/copy"], [f"{BASE}/a"])


# ── removals ───────────────────────────────────────────────────────────────
def test_a_page_goes_only_after_two_not_founds(crawls, update, live):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update()
    crawls.run({"/fees": FEES}, gone=["/bus"])
    assert update().removed == []
    crawls.run({"/fees": FEES}, gone=["/bus"])
    assert update().removed == [f"{BASE}/bus"]
    assert "Transport" not in texts(live)
    crawls.run({"/fees": FEES, "/bus": BUS})
    assert update().new == [f"{BASE}/bus"]


def test_two_checks_in_quick_succession_count_as_one(crawls, update):
    crawls.run({"/fees": FEES, "/bus": BUS}, hours=0.1)
    crawls.run({"/fees": FEES}, gone=["/bus"], hours=0.1)
    crawls.run({"/fees": FEES}, gone=["/bus"], hours=0.1)
    update()
    assert versions.removals(crawls.data / "sites" / SITE) == ({f"{BASE}/bus"}, set())


def test_a_page_that_cannot_be_reached_stays(crawls, update, live):
    crawls.run({"/fees": FEES, "/bus": BUS})
    for _ in range(4):
        crawls.run({"/fees": FEES}, failed=["/bus"])
    update()
    assert "Transport" in texts(live)


def test_a_site_that_empties_at_once_keeps_its_answers(crawls, update, live):
    many = {f"/p{n}": page(f"Subject{n}") for n in range(20)}
    crawls.run(many)
    update()
    crawls.run({path: page("Maintenance") for path in many})
    report = update()
    assert len(report.held) == 19 and "--allow-removals" in report.warning
    assert "Subject7" in texts(live)

    crawls.run(many)
    assert update().warning == ""
    crawls.run({"/p0": many["/p0"]}, gone=[p for p in many if p != "/p0"])
    crawls.run({"/p0": many["/p0"]}, gone=[p for p in many if p != "/p0"])
    assert len(update().held) == 19
    assert update(allow_removals=True).documents == 1


def test_pages_that_only_moved_are_not_held(crawls, update):
    many = {f"/index/{n}": page(f"Subject{n}") for n in range(20)}
    crawls.run(many)
    update()
    moved = {path.replace("/index", ""): text for path, text in many.items()}
    crawls.run(moved, gone=many)
    report = update()
    assert report.documents == 20 and not report.held


def test_a_site_that_is_down_proves_nothing(crawls, update):
    crawls.run({"/fees": FEES, "/bus": BUS})
    for _ in range(3):
        crawls.run({}, gone=["/fees", "/bus"])
    assert versions.removals(crawls.data / "sites" / SITE) == (set(), set())


def test_a_section_taken_out_of_the_crawl_leaves_the_index(crawls, update):
    crawls.run({f"/old/{n}": page(f"Subject{n}") for n in range(20)} | {"/fees": FEES})
    update()
    report = update(in_scope=lambda url: "/old/" not in url)
    assert len(report.removed) == 20 and not report.held


# ── things that go wrong ───────────────────────────────────────────────────
def test_a_page_that_cannot_be_read_keeps_its_old_text(crawls, update, live, monkeypatch):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update()
    crawls.run({"/fees": page("Tuition", "Changed."), "/bus": BUS})
    real = updater.extract_documents

    def broken(folder, config, failures):
        failures.append("x")
        return real(folder, config)

    monkeypatch.setattr(updater, "extract_documents", broken)
    report = update()
    assert report.unreadable == [f"{BASE}/fees"] and "could not be read" in report.warning
    assert "Tuition" in texts(live) and "Changed" not in texts(live)

    monkeypatch.setattr(updater, "extract_documents", real)
    assert update().changed == [f"{BASE}/fees"]
    assert "Changed" in texts(live)


def test_an_update_that_fails_changes_nothing_and_is_not_paid_for_twice(
    crawls, update, live, embedder, monkeypatch
):
    monkeypatch.setattr(updater, "EMBED_AT_ONCE", 2)
    crawls.run({"/fees": FEES})
    update()
    crawls.run({f"/p{n}": page(f"Subject{n}") for n in range(6)})
    embedder.fail_after = 5
    with pytest.raises(RuntimeError):
        update()
    assert "Subject" not in texts(live)

    embedder.fail_after = 10**9
    update()
    assert len(embedder.asked) == len(set(embedder.asked)) == 7


def test_a_reader_with_the_old_index_open_is_not_disturbed(crawls, update, live):
    crawls.run({"/fees": FEES})
    update()
    old = store.resolve_index(live)
    crawls.run({"/fees": page("Tuition", "New.")})
    update()
    assert (old / "chunks.jsonl").exists()
    crawls.run({"/fees": page("Tuition", "Newer.")})
    update()
    assert len(list(live.glob("gen-*"))) == 2


def test_no_capture_at_all_is_an_error(update):
    with pytest.raises(ValueError, match="no readable page"):
        update()


# ── settings ───────────────────────────────────────────────────────────────
def test_keyword_only_needs_no_provider(crawls, update, live, monkeypatch):
    monkeypatch.setattr(updater, "build_embedder", lambda **_: pytest.fail("not needed"))
    crawls.run({"/fees": FEES, "/bus": BUS})
    update({"retrieval_mode": "sparse"})
    assert not (store.resolve_index(live) / "vectors.npy").exists()
    assert "Transport" in ask(live, "transport")[0]


def test_new_settings_are_applied_without_embedding_known_text_again(
    crawls, update, live, embedder
):
    crawls.run({"/fees": FEES})
    first = update()
    embedder.asked.clear()
    second = update({"retrieval_mode": "hybrid"})
    assert second.generation != first.generation and embedder.asked == []
    config = read_json(store.resolve_index(live) / "index_meta.json")["config"]
    assert config["retrieval_mode"] == "hybrid"
    update({"embedding_model": "other"})
    assert len(embedder.asked) == 1


def test_titles_are_embedded_too_when_the_config_says_so(crawls, update, live, embedder):
    crawls.run({"/fees": FEES})
    update({"embed_titles": True})
    assert [text.split("\n")[0] for text in embedder.asked] == ["/fees"]
    assert not texts(live).startswith("/fees")  # for the search only, not shown

    embedder.asked.clear()
    update({"embed_titles": True})  # nothing new, and the vectors stay known
    update({"embed_titles": True, "hybrid_candidate_k": 50})
    assert embedder.asked == []


def test_a_live_index_is_searched_by_word_and_by_meaning(crawls, update, live):
    crawls.run({"/fees": FEES, "/exams": EXAMS})
    settings = {"retrieval_mode": "hybrid", "english_search": True, "embed_titles": True}
    update({**settings, "hybrid_candidate_k": 7})
    found = load_retriever(live)
    assert isinstance(found, retriever.HybridRetriever) and found.candidate_k == 7
    assert "Tuition" in ask(live, "tuition")[0]


def test_rebuild_reads_everything_again(crawls, update, embedder, monkeypatch):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update()
    read = []
    real = updater._read
    monkeypatch.setattr(updater, "_read", lambda *a: read.append(1) or real(*a))
    embedder.asked.clear()
    update(rebuild=True)
    assert len(read) == 2 and embedder.asked == []


# ── Qdrant ─────────────────────────────────────────────────────────────────
QDRANT = {"backend": "qdrant", "collection": "uni-v1"}


def points(client) -> dict[str, str]:
    (collection,) = client.get_collections().collections
    rows, _ = client.scroll(collection.name, limit=1000)
    return {row.payload["canonical_url"].removeprefix(BASE): row.payload["text"] for row in rows}


def test_qdrant_follows_the_index(crawls, update, live, qdrant, monkeypatch):
    crawls.run({"/fees": FEES, "/bus": BUS, "/exams": EXAMS})
    update(QDRANT)
    assert set(points(qdrant)) == {"/fees", "/bus", "/exams"}

    sent = []
    real = store.QdrantStore.add
    monkeypatch.setattr(
        store.QdrantStore, "add", lambda self, c, v: sent.extend(c) or real(self, c, v)
    )
    crawls.run({"/fees": page("Tuition", "New."), "/exams": EXAMS}, gone=["/bus"])
    crawls.run({"/exams": EXAMS}, gone=["/bus"])
    update(QDRANT)
    assert [chunk.canonical_url for chunk in sent] == [f"{BASE}/fees"]
    assert set(points(qdrant)) == {"/fees", "/exams"} and "New." in points(qdrant)["/fees"]
    assert "Examination" in ask(live, "Examination")[0]


@pytest.mark.parametrize("titles", [True, False])
def test_vectors_with_or_without_titles_reach_qdrant(crawls, update, live, qdrant, titles):
    crawls.run({"/fees": FEES, "/exams": EXAMS})
    update({**QDRANT, "embed_titles": not titles})
    update({**QDRANT, "embed_titles": titles})
    index = store.resolve_index(live)
    ids = [c.chunk_id for c in read_jsonl(index / "chunks.jsonl", Chunk.from_dict)]
    (collection,) = [c.name for c in qdrant.get_collections().collections]
    for id, vector in zip(ids, np.load(index / "vectors.npy")):
        (point,) = qdrant.retrieve(collection, [store._point_id(id)], with_vectors=True)
        assert np.allclose(point.vector, vector, atol=1e-5)


def test_qdrant_is_repaired_after_a_stop_half_way(crawls, update, live, qdrant, monkeypatch):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update(QDRANT)

    real = store.QdrantStore.add

    def dies(self, chunks, vectors):
        real(self, chunks[:1], vectors[:1])
        raise ConnectionError("network")

    crawls.run({"/fees": page("Tuition", "Wrong."), "/bus": page("Transport", "Wrong.")})
    monkeypatch.setattr(store.QdrantStore, "add", dies)
    with pytest.raises(ConnectionError):
        update(QDRANT)
    monkeypatch.setattr(store.QdrantStore, "add", real)

    # The site goes back to what the index still says, so nothing looks changed.
    crawls.run({"/fees": FEES, "/bus": BUS})
    update(QDRANT)
    assert "Wrong" not in " ".join(points(qdrant).values())


def test_a_lost_collection_is_refilled_without_embedding(crawls, update, qdrant, embedder):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update(QDRANT)
    (collection,) = qdrant.get_collections().collections
    qdrant.delete_collection(collection.name)
    embedder.asked.clear()
    update(QDRANT)
    assert set(points(qdrant)) == {"/fees", "/bus"} and embedder.asked == []


def test_a_collection_of_unknown_origin_is_left_alone(crawls, update, live, qdrant):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update(QDRANT)
    shutil.rmtree(live)
    shutil.rmtree(crawls.data / "sites" / SITE / "uni-000")
    crawls.run({"/exams": EXAMS})
    with pytest.raises(ValueError, match="--rebuild"):
        update(QDRANT)
    assert set(points(qdrant)) == {"/fees", "/bus"}
    update(QDRANT, rebuild=True)
    assert set(points(qdrant)) == {"/exams"}


def test_old_collections_are_deleted_and_going_back_works(crawls, update, live, qdrant):
    crawls.run({"/fees": FEES})
    update(QDRANT)
    update({**QDRANT, "embedding_model": "other"})
    assert len(qdrant.get_collections().collections) == 1
    update(QDRANT)
    update()
    assert qdrant.get_collections().collections == []
    update(QDRANT)
    assert set(points(qdrant)) == {"/fees"}


def test_an_old_collection_that_cannot_be_deleted_is_tried_again(
    crawls, update, live, qdrant, monkeypatch
):
    crawls.run({"/fees": FEES})
    update(QDRANT)
    real = updater.drop_collection
    monkeypatch.setattr(updater, "drop_collection", lambda _: 1 / 0)
    update()
    monkeypatch.setattr(updater, "drop_collection", real)
    update(QDRANT)
    update()
    assert qdrant.get_collections().collections == []


# ── private files ──────────────────────────────────────────────────────────
@pytest.fixture
def readable_files(monkeypatch):
    """Files hold their text as it is, so no PDF has to be made."""

    def parse(path):
        text = Path(path).read_text()
        if text == "broken":
            raise ValueError("broken")
        return {"text": text, "empty": not text, "tables": []}

    from engine.knowledge import documents

    name = "parse_document" if hasattr(documents, "parse_document") else "build_parser"
    monkeypatch.setattr(documents, name, parse if name == "parse_document" else lambda _: parse)


NOC = "No Objection Certificate. Passport of the applicant, national ID 123. " * 5


GARBLED = b"l1l| n0t rea|ly te xt ~~ 77 " * 9


def everything_in(live: Path) -> bytes:
    return b"".join(path.read_bytes() for path in live.rglob("*") if path.is_file())


def test_passport_nocs_never_reach_the_index(crawls, update, live, embedder, readable_files):
    files = {
        "/f/1.pdf": (NOC.encode(), ""),
        "/f/2.pdf": (GARBLED, "Details | NOC for a colleague"),
        "/f/3.pdf": (GARBLED + b"3", ""),
        "/f/6.pdf": (GARBLED + b"6", "NOC2024 Rahim"),
        "/f/7.pdf": (GARBLED + b"7", "NOC_Rahim.pdf"),
        "/f/calendar.pdf": (page("Calendar").encode(), "Academic calendar"),
        "/f/4.pdf": (page("Routine").encode(), "Class routine"),
        "/f/5.pdf": (page("The network operations centre").encode(), "NOC report"),
        "/f/NOC_Rahim.pdf": (GARBLED + b"8", "Download"),
        "/copy/of/2.pdf": (GARBLED, "Details"),
    }
    secret = ["/copy/of/2.pdf"] + [f"/f/{n}.pdf" for n in (1, 2, 3, 6, 7, "NOC_Rahim")]
    # The menu there links to ordinary files as well.
    listing = {"/notices/noc": [f"{BASE}/f/3.pdf", f"{BASE}/f/calendar.pdf"]}
    crawls.run({"/": page("Home"), "/notices/noc": page("Orders")}, files=files, links=listing)
    report = update()
    assert report.withheld == [BASE + path for path in secret]
    assert all(word in texts(live) for word in ("Routine", "network operations", "Calendar"))

    # The list has moved on, the labels are gone, and so is the crawl that had them.
    plain = {path: (content, "Details") for path, (content, _) in files.items()}
    crawls.run({"/": page("Home"), "/notices/noc": page("Orders", "More.")}, files=plain)
    shutil.rmtree(crawls.data / "sites" / SITE / "uni-000")
    for rebuild in (False, True):
        assert update(rebuild=rebuild).withheld == [BASE + path for path in secret]

    assert b"Passport" not in everything_in(live) and b"n0t rea" not in everything_in(live)
    assert not any("Passport" in text or "n0t" in text for text in embedder.asked)


def test_a_label_seen_in_any_crawl_counts(crawls, update, live, readable_files):
    crawls.run({"/": page("Home")}, files={"/f.pdf": (GARBLED, "NOC for a colleague")})
    crawls.run({"/": page("Home")}, files={"/f.pdf": (GARBLED, "Details")})
    assert update().withheld == [f"{BASE}/f.pdf"]


def test_a_letter_published_as_a_page_is_withheld(crawls, update, live):
    crawls.run({"/": page("Home"), "/notices/noc": page("List"), "/notices/noc/9": NOC})
    assert update().withheld == [f"{BASE}/notices/noc/9"]
    assert "Passport" not in texts(live)


def test_pages_of_a_network_operations_centre_are_not_letters(crawls, update):
    crawls.run({"/noc/contact": page("The network operations centre helpdesk"), "/noc": BUS})
    assert update().withheld == []


def test_one_private_page_does_not_take_others_with_it(crawls, update, live):
    many = {f"/p{n}": page(f"Subject{n}") for n in range(20)}
    crawls.run(many)
    update()
    # Everything but the title is the same everywhere, and so is the fingerprint.
    same = "Scheduled maintenance. National ID service is down. " + page("Work")
    crawls.run({**dict.fromkeys(many, same), "/notices/noc/1": same})
    report = update()
    assert report.withheld == [f"{BASE}/notices/noc/1"]
    assert f"{BASE}/p3" not in report.withheld


def test_crawls_from_before_headings_were_recorded(crawls, update, live, readable_files):
    run_dir = crawls.run(
        {"/": page("Home"), "/notice/9": NOC}, files={"/f.pdf": (GARBLED, "")}
    )
    rows = [json.loads(line) for line in (run_dir / "pages.jsonl").open()]
    for row in rows:
        row["meta"].pop("heading", None)
        row["meta"].pop("document_labels", None)
        if row["url"] == f"{BASE}/":
            home = run_dir / row["content_path"]
            home.write_text(home.read_text() + '<a href="/f.pdf">NOC for Rahim</a>')
            row["document_links"] = [f"{BASE}/f.pdf"]
        if row["url"].endswith("/9"):
            letter = run_dir / row["content_path"]
            letter.write_text(letter.read_text().replace("<title>/notice/9", "<title>NOC for X"))
    (run_dir / "pages.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert update().withheld == [f"{BASE}/f.pdf", f"{BASE}/notice/9"]


def test_the_menu_of_a_page_about_an_noc_is_not_withheld(crawls, update, readable_files):
    files = {f"/{n}.pdf": (page(f"Subject{n}").encode(), f"Subject{n}") for n in range(5)}
    files["/letter.pdf"] = (GARBLED, "Download")
    links = {"/notice/9": [BASE + path for path in files]}
    run_dir = crawls.run({"/": page("Home"), "/notice/9": page("Go")}, files=files, links=links)
    rows = [json.loads(line) for line in (run_dir / "pages.jsonl").open()]
    rows[1]["meta"]["heading"] = "No Objection Certificate (NOC) for Passport"
    (run_dir / "pages.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert update().withheld == [f"{BASE}/letter.pdf", f"{BASE}/notice/9"]


def test_a_letter_with_an_id_number_is_withheld_whatever_its_page_is_called(
    crawls, update, live
):
    letter = page("The university has no objection to a passport", "National ID 1990123456789.")
    crawls.run({"/": page("Home"), "/notice/9": letter})
    assert update().withheld == [f"{BASE}/notice/9"]
    assert b"1990123456789" not in everything_in(live)


def test_a_file_withheld_by_mistake_can_be_released(crawls, update, live, readable_files):
    circular = page("Applicants need a valid passport and an NOC. Scholarship").encode()
    crawls.run({"/": page("Home")}, files={"/s.pdf": (circular, "Scholarship")})
    assert update().withheld == [f"{BASE}/s.pdf"]

    path = live / "withheld.json"
    saved = read_json(path)
    saved["released"], saved["withheld"] = saved["withheld"], {}
    path.write_text(json.dumps(saved))
    for _ in range(2):
        assert update().withheld == []
        assert "Scholarship" in texts(live)


def test_odd_characters_in_a_title_do_not_hide_a_page(crawls, update):
    run_dir = crawls.run({"/fees": FEES, "/bus": BUS})
    rows = [json.loads(line) for line in (run_dir / "pages.jsonl").open()]
    rows[0]["meta"]["heading"] = "Admission\u2028notice\x85"
    (run_dir / "pages.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
    )
    assert update().documents == 2


def test_text_found_private_later_is_wiped_everywhere(
    crawls, update, live, qdrant, readable_files
):
    marked = GARBLED + b"SECRETWORD"
    crawls.run({"/": page("Home")}, files={"/f.pdf": (marked, "")})
    update(QDRANT)
    assert b"SECRETWORD" in everything_in(live)
    crawls.run({"/": page("Home")}, files={"/f.pdf": (marked, "NOC for a colleague")})
    update(QDRANT)
    assert b"SECRETWORD" not in everything_in(live)
    assert set(points(qdrant)) == {"/"}


def test_private_text_is_not_kept_when_the_file_cannot_be_read(
    crawls, update, live, readable_files, monkeypatch
):
    many = {f"/p{n}": page(f"Subject{n}") for n in range(9)}
    monkeypatch.setattr(private, "is_private", lambda *_, **__: False)
    crawls.run({"/": page("Home"), **many}, files={"/f.pdf": (NOC.encode(), "")})
    update()
    monkeypatch.undo()
    monkeypatch.setattr(updater, "build_embedder", lambda **_: FakeEmbedder())
    crawls.run({"/": page("Home")}, files={"/f.pdf": (b"broken", "")}, gone=many)
    crawls.run({"/": page("Home")}, files={"/f.pdf": (b"broken", "")}, gone=many)
    report = update()
    assert report.withheld == [f"{BASE}/f.pdf"] and len(report.held) == 9
    assert b"Passport" not in everything_in(live)


@pytest.mark.parametrize(
    ("text", "label", "expected"),
    [
        ("has no objection to the issue of a pass-\nport", "NOC for X", True),
        ("No Objection Certificate for a passpon", "", True),
        (page("This office has no objection"), "NOC for X", True),
        ("অনাপত্তি সনদ পাসপ\u09c7\u09beর্ট", "", True),
        (
            page("Send two passport size photographs and an NOC from the employer"),
            "Job circular",
            False,
        ),
        (
            "অনাপত্তি পত্র এবং ৩ কপি পাসপোর্ট সাইজের ছবি "
            + "আবেদন করা হতে হবে এবং জন্য এই না " * 9,
            "নিয়োগ বিজ্ঞপ্তি",
            False,
        ),
        (page("No objection to travel abroad. National ID: 1990 123456 789"), "Details", True),
        (page("অনাপত্তি সনদ। জাতীয় পরিচয়পত্র নং ১৯৯০১২৩৪৫৬৭৮৯"), "Details", True),
        (page("Attach the NOC, your national ID and date of birth"), "Job circular", False),
        ("NOC phone 111 222 network team", "Contacts", False),
        (page("Holiday"), "Holiday notice", False),
    ],
)
def test_what_counts_as_private(text, label, expected):
    assert private.is_private(text, label) is expected


def test_a_file_that_becomes_private_is_purged_from_old_generations(
    crawls, update, live, readable_files
):
    crawls.run({"/a": FEES}, files={"/f.pdf": (page("SECRETWORD").encode(), "")})
    update()
    crawls.run({"/a": FEES}, files={"/f.pdf": (NOC.encode(), "")})
    update()
    left = [p.read_bytes() for p in live.glob("gen-*/*")]
    assert not any(b"SECRETWORD" in content for content in left)


@pytest.mark.parametrize(
    ("url", "listing"),
    [
        ("https://u.test/notices/noc", True),
        ("https://u.test/NOC/list", True),
        ("https://u.test/notices?category=noc", True),
        ("https://u.test/notices/noc-list", True),
        ("https://u.test/notices/no-objection", True),
        ("https://u.test/nocreport", False),
        ("https://u.test/knock", False),
    ],
)
def test_which_pages_list_nocs(url, listing):
    assert private.is_noc_listing(url) is listing


# ── Without the tokenizer ──────────────────────────────────────────────────


@pytest.fixture
def no_tokenizer(monkeypatch):
    def turn_off():
        def refuse(*_):
            raise TokenizerUnavailable("no network")

        monkeypatch.setattr(updater, "chunk_document", refuse)

    return turn_off


def test_taking_a_page_out_needs_no_tokenizer(crawls, update, live, embedder, no_tokenizer):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update()
    crawls.run({"/fees": FEES}, gone=["/bus"])
    crawls.run({"/fees": FEES}, gone=["/bus"])
    embedder.asked.clear()
    no_tokenizer()

    assert update().removed == [f"{BASE}/bus"]
    assert "Transport" not in texts(live) and "Tuition" in texts(live)
    assert embedder.asked == []


def test_changed_pages_wait_for_the_tokenizer(crawls, update, live, no_tokenizer, monkeypatch):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update()
    crawls.run({"/fees": page("Tuition", "Now 900 taka."), "/bus": BUS, "/exams": EXAMS})
    real = updater.chunk_document
    no_tokenizer()

    result = update()
    assert result.unreadable == [f"{BASE}/exams", f"{BASE}/fees"]
    assert "900" not in texts(live) and "Tuition" in texts(live)

    monkeypatch.setattr(updater, "chunk_document", real)
    result = update()
    assert (result.changed, result.new) == ([f"{BASE}/fees"], [f"{BASE}/exams"])
    assert "900" in texts(live) and "Examination" in texts(live)


def test_a_first_index_without_the_tokenizer_says_why(crawls, update, no_tokenizer):
    crawls.run({"/fees": FEES})
    no_tokenizer()
    with pytest.raises(TokenizerUnavailable, match="no network"):
        update()


def test_only_changed_documents_are_cut_again(crawls, update, monkeypatch):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update()
    cut, real = [], updater.chunk_document
    monkeypatch.setattr(
        updater, "chunk_document", lambda doc, c: cut.append(doc.canonical_url) or real(doc, c)
    )
    crawls.run({"/fees": page("Tuition", "New."), "/bus": BUS})
    update()
    assert cut == [f"{BASE}/fees"]

    monkeypatch.setattr(updater, "CHUNKER", "next")
    update()
    assert sorted(cut[1:]) == [f"{BASE}/bus", f"{BASE}/fees"]
    assert update().embedded == 0 and len(cut) == 3


def test_a_moved_page_or_a_twin_needs_no_tokenizer(crawls, update, live, no_tokenizer):
    old = {f"/p{n}": page(f"Subject{n}") for n in range(9)}
    crawls.run({"/": page("Home"), "/fees": FEES, "/tuition-fees": FEES, **old})
    update()
    new = {"/": page("Home"), "/tuition-fees": FEES, **{f"/en{k}": v for k, v in old.items()}}
    for _ in range(2):
        crawls.run(new, gone=["/fees", *old])
    no_tokenizer()

    result = update()
    assert (result.documents, result.unreadable) == (11, [])
    chunks = list(read_jsonl(store.resolve_index(live) / "chunks.jsonl", Chunk.from_dict))
    assert {c.canonical_url for c in chunks} == {BASE + path for path in new}
    assert len({c.chunk_id for c in chunks}) == len(chunks)


# ── Text kept from before ──────────────────────────────────────────────────

LETTER = page("This office has no objection to the higher study of Somebody and the")


def test_a_vanished_letter_is_withheld_once_the_site_calls_it_an_noc(
    crawls, update, live, readable_files
):
    many = {f"/p{n}": page(f"Subject{n}") for n in range(9)}
    crawls.run({"/": page("Home"), **many}, files={"/f.pdf": (LETTER.encode(), "")})
    update()
    for _ in range(2):
        crawls.run({"/": page("Home")}, gone=[*many, "/f.pdf"])
    assert len(update().held) == 10 and "Somebody" in texts(live)

    crawls.run(
        {"/": page("Home"), "/notices/noc": page("List")},
        links={"/notices/noc": [f"{BASE}/f.pdf"]}, gone=["/f.pdf"],
    )
    result = update()
    assert result.withheld == [f"{BASE}/f.pdf"] and len(result.held) == 9
    assert "Somebody" not in texts(live)
    assert update().withheld == [f"{BASE}/f.pdf"]


@pytest.mark.parametrize("now", [b"broken", page("Holiday").encode()], ids=["unread", "uncut"])
def test_old_text_goes_when_its_copy_is_withheld(
    now, crawls, update, live, readable_files, no_tokenizer
):
    crawls.run({"/": page("Home")}, files={"/f.pdf": (LETTER.encode(), "")})
    update()
    assert "Somebody" in texts(live)
    crawls.run(
        {"/": page("Home")},
        files={"/f.pdf": (now, ""), "/g.pdf": (LETTER.encode(), "NOC for Somebody")},
    )
    if now != b"broken":
        no_tokenizer()
    for _ in range(2):
        assert f"{BASE}/g.pdf" in update().withheld
        assert "Somebody" not in texts(live)


def test_a_file_is_read_again_after_the_ocr_server_was_down(crawls, update, live, monkeypatch):
    down, read = [True], []

    def extract(folder, config, failures):
        (row,) = read_jsonl(Path(folder) / "pages.jsonl")
        read.append(row["canonical_url"])
        out = Path(folder) / "documents.jsonl"
        out.write_text("")
        if down[0]:
            notes = [{"url": row["url"], "path": "", "pages": {"ocr_failed": [1]}}]
            out.with_suffix(".unread.json").write_text(json.dumps(notes))
        else:
            text = page("Scan")
            doc = {
                "doc_id": "x", "source_url": row["url"], "canonical_url": row["canonical_url"],
                "title": "Scan", "text": text, "content_hash": content_hash(text), "fetched_at": "",
            }
            out.write_text(json.dumps(doc) + "\n")
        return out

    crawls.run({"/fees": FEES})
    update()
    monkeypatch.setattr(updater, "extract_documents", extract)
    crawls.run({"/fees": FEES}, files={"/scan.pdf": (b"scan", "")})
    assert update().unreadable == [f"{BASE}/scan.pdf"]

    # Not again and again: a page may be impossible to read.
    assert update().unreadable == [f"{BASE}/scan.pdf"] and len(read) == 1

    down[0] = False
    monkeypatch.setattr(updater, "RETRY", timedelta(0))
    assert update().new == [f"{BASE}/scan.pdf"]
    assert read == [f"{BASE}/scan.pdf"] * 2
    assert update().unreadable == [] and len(read) == 2


def test_a_withheld_letter_saved_again_is_still_withheld(crawls, update, live, readable_files):
    crawls.run({"/": page("Home")}, files={"/g.pdf": (LETTER.encode(), "NOC for Somebody")})
    assert update().withheld == [f"{BASE}/g.pdf"]
    again = {
        "/g.pdf": (LETTER.encode(), "NOC for Somebody"),
        "/f.pdf": (LETTER.encode() + b" ", "Info"),
    }
    crawls.run({"/": page("Home")}, files=again)
    assert update().withheld == [f"{BASE}/f.pdf", f"{BASE}/g.pdf"]
    assert "Somebody" not in texts(live)


def test_half_a_text_is_not_judged_for_good(crawls, update, live, readable_files, monkeypatch):
    real, half = updater._read, [True]
    monkeypatch.setattr(
        updater, "_read", lambda *args: (real(*args)[0], not (half[0] and args[1].is_file))
    )
    judge = private.is_private
    monkeypatch.setattr(
        private, "is_private", lambda text, *a, **k: half[0] or judge(text, *a, **k)
    )
    crawls.run({"/": page("Home")}, files={"/r.pdf": (page("Routine").encode(), "Routine")})
    result = update()
    assert result.withheld == result.unreadable == [f"{BASE}/r.pdf"]
    half[0] = False
    assert update().new == [f"{BASE}/r.pdf"]


def test_an_unread_new_version_is_judged_once_it_is_read(crawls, update, live, readable_files):
    crawls.run({"/": page("Home")}, files={"/s.pdf": (LETTER.encode(), "")})
    update()
    run = crawls.run(
        {"/": page("Home")}, files={"/s.pdf": (page("Holiday").encode(), "NOC and holidays")}
    )
    capture = run / "docs/s.pdf"
    good = capture.read_bytes()
    capture.unlink()
    assert update().withheld == [f"{BASE}/s.pdf"]
    assert "Somebody" not in texts(live)

    # Not remembered against the new file, which only its own text can condemn.
    capture.write_bytes(good)
    saved = live / "withheld.json"
    assert not saved.is_file() or read_json(saved)["withheld"] == {}
    assert "Holiday" not in texts(live) and update().unreadable == []


def test_private_text_goes_even_if_all_must_be_cut_again(
    crawls, update, live, readable_files, no_tokenizer, monkeypatch
):
    crawls.run({"/fees": FEES}, files={"/f.pdf": (LETTER.encode(), "")})
    update()
    crawls.run({"/fees": FEES}, files={"/f.pdf": (LETTER.encode(), "NOC for Somebody")})
    real = updater.chunk_document
    monkeypatch.setattr(updater, "CHUNKER", "next")
    no_tokenizer()
    assert update().withheld == [f"{BASE}/f.pdf"]
    assert "Somebody" not in texts(live) and "Tuition" in texts(live)

    cut = []
    monkeypatch.setattr(updater, "chunk_document", lambda *a: cut.append(a) or real(*a))
    update()
    update()
    assert len(cut) == 1


# ── after an accident ──────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "name", ["current.json", "documents.jsonl", "chunks.jsonl", "index_meta.json"]
)
def test_an_index_damaged_by_a_power_cut_is_built_again(crawls, update, live, embedder, name):
    crawls.run({"/fees": FEES, "/bus": BUS})
    update()
    asked = len(embedder.asked)
    path = live / name if name == "current.json" else store.resolve_index(live) / name
    path.write_text("")

    assert update().documents == 2
    assert "Tuition" in ask(live, "tuition")[0]
    assert len(embedder.asked) == asked + 1  # the question; the pages come from the cache


def test_a_half_deleted_old_generation_stops_nothing(crawls, update, live):
    crawls.run({"/fees": FEES})
    update()
    old = store.resolve_index(live)
    crawls.run({"/fees": page("Tuition", "New.")})
    update()
    (old / "documents.jsonl").unlink()
    crawls.run({"/fees": page("Tuition", "Newer.")})
    assert update().changed == [f"{BASE}/fees"]
    assert not old.exists()


def test_a_clock_set_back_does_not_delete_the_index_in_use(crawls, update, live):
    crawls.run({"/fees": FEES})
    update()
    for year in ("2090", "2091"):
        name = f"gen-{year}0101T000000000000Z"
        store.resolve_index(live).rename(live / name)
        (live / "current.json").write_text(json.dumps({"generation": name}))
        crawls.run({"/fees": page("Tuition", year)})
        update()
    assert "2091" in ask(live, "tuition")[0]
    assert len(list(live.glob("gen-*"))) == 2


def test_a_csv_is_not_a_web_page(crawls, update, live):
    run_dir = crawls.run({"/fees": FEES, "/list": page("Applicant")})
    path = run_dir / "pages.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    (run_dir / "docs").mkdir()
    (run_dir / rows[1]["content_path"]).rename(run_dir / "docs/list.csv")
    rows[1]["content_path"] = "docs/list.csv"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    assert update({"file_types": ["html"]}).documents == 1
    assert "Applicant" not in texts(live)


def test_a_parser_without_its_keys_fails_the_update(crawls, update, monkeypatch):
    monkeypatch.setenv("DOCLING_URL", "")
    monkeypatch.setenv("DOCLING_API_KEY", "")
    crawls.run({"/fees": FEES})
    with pytest.raises(ValueError, match="DOCLING_URL"):
        update(extract=ExtractConfig(parser="docling"))


def test_programs_that_are_not_installed_are_named(crawls, update, monkeypatch):
    from engine.knowledge import pdf

    def none():
        raise RuntimeError("LibreOffice is needed to read .doc files")

    monkeypatch.setattr(updater, "find_soffice", none)
    monkeypatch.setattr("pytesseract.get_languages", lambda: ["eng", "osd"])
    assert "ben" in pdf.ocr_problem()
    with pytest.raises(RuntimeError, match="tesseract-ocr-ben"):
        pdf.extract_ocr("any.pdf")

    crawls.run({"/fees": FEES}, files={"/a.pdf": (b"%PDF-broken", ""), "/b.doc": (b"broken", "")})
    warning = update().warning
    assert "2 pages or files could not be read" in warning
    assert "LibreOffice is needed" in warning and "no data for ben" in warning


@pytest.mark.parametrize("name", ["current.json", "chunks.jsonl", "documents.jsonl"])
def test_a_damaged_index_does_not_hide_that_the_site_emptied(crawls, update, live, name):
    crawls.run({f"/p{n}": page(f"Subject{n}") for n in range(20)})
    update()
    crawls.run({"/p0": page("Subject0", "New.")})
    update()  # so that there is an earlier generation to compare with
    crawls.run({f"/p{n}": page("Maintenance") for n in range(20)})
    assert len(update().held) == 19
    path = live / name if name == "current.json" else store.resolve_index(live) / name
    path.write_text("")

    report = update()
    assert len(report.held) >= 18 and "Subject7" in texts(live)


def test_a_damaged_index_with_nothing_to_compare_needs_a_person(crawls, update, live):
    crawls.run({"/fees": FEES})
    update()
    (store.resolve_index(live) / "documents.jsonl").write_text("")
    report = update()
    assert report.unchecked and "check that nothing is missing" in report.warning
    assert not update().unchecked


def test_a_disk_that_fails_to_answer_is_not_damage(crawls, update, live, monkeypatch):
    crawls.run({"/fees": FEES})
    update()
    before = store.resolve_index(live)

    def fails(_path):
        raise OSError(24, "Too many open files")

    with monkeypatch.context() as patch:
        patch.setattr(updater, "resolve_index", fails)
        with pytest.raises(OSError, match="Too many"):
            update()
    assert store.resolve_index(live) == before and "Tuition" in texts(live)


def test_lost_vectors_are_noticed(crawls, update, live):
    crawls.run({"/fees": FEES})
    update()
    (store.resolve_index(live) / "vectors.npy").write_bytes(b"")
    update()
    assert "Tuition" in ask(live, "tuition")[0]


def test_a_damaged_index_stays_until_there_is_a_new_one(
    crawls, update, live, embedder, readable_files
):
    crawls.run({"/fees": FEES}, files={"/f/1.pdf": (NOC.encode(), "")})
    assert update().withheld
    current = store.resolve_index(live)
    with (current / "documents.jsonl").open("a") as out:
        out.write("{cut")
    crawls.run({"/fees": page("Tuition", "New.")})
    embedder.fail_after = 0
    with pytest.raises(RuntimeError):
        update()
    assert (current / "chunks.jsonl").exists()


def test_a_damaged_list_of_private_files_is_named(crawls, update, live):
    crawls.run({"/fees": FEES})
    update()
    (live / "withheld.json").write_text("")
    with pytest.raises(ValueError, match="withheld.json is damaged"):
        update()


def test_a_short_page_is_kept_when_it_says_how_to_reach_someone(crawls, update):
    crawls.run({
        "/mail": "Head of Civil Engineering headce@uni.test",
        "/phone": "Registrar 02-334490141, Ext: 2100",
        "/dates": "Session 2024-2025, updated 2026-12-25",
        "/empty": "No Research added!",
    })
    assert update().new == [BASE + "/mail", BASE + "/phone"]


def test_a_site_may_index_everything_it_publishes(crawls, update, live, readable_files):
    pages = {"/": page("Home"), "/noc": page("NOC list")}
    crawls.run(pages, files={"/f/1.pdf": (NOC.encode(), "")})
    assert update().withheld
    everything = update({"include_private": True})
    assert not everything.withheld and "Passport" in texts(live)
    # Without the setting it is withheld again.
    assert update().withheld and b"Passport" not in everything_in(live)
    with pytest.raises(ValueError, match="include_private"):
        update({"include_private": "yes"})
