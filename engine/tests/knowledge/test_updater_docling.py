"""The updater with files read by Docling, as a site with scans and workbooks needs."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from engine.contracts.documents import Chunk
from engine.contracts.jsonio import read_jsonl
from engine.knowledge import store, updater
from engine.knowledge.docling import DoclingParser
from engine.knowledge.documents import ExtractConfig

from .test_docling_ocr import PROSE, FakeDocling, FakeOcr, _parser, _pdf, _table
from .test_updater import BASE, crawls, embedder, live, page, texts, update  # noqa: F401

DOCLING = ExtractConfig(parser="docling", min_text_chars=10)
SCAN = f"{BASE}/scan.pdf"


@pytest.fixture
def reader(monkeypatch):
    """Sets what the servers answer from now on."""

    def use(fake_docling, fake_ocr=None):
        parser = _parser(fake_docling, fake_ocr)
        monkeypatch.setattr(DoclingParser, "from_env", classmethod(lambda cls, rapidocr: parser))

    monkeypatch.setattr(updater, "RETRY", timedelta(0))
    return use


def _file(tmp_path, *pages):
    return _pdf(tmp_path / "made.pdf", pages).read_bytes()


def _chunks(live):  # noqa: F811
    return list(read_jsonl(store.resolve_index(live) / "chunks.jsonl", Chunk.from_dict))


def test_a_scan_is_finished_once_ocr_is_back(crawls, update, live, reader, tmp_path):  # noqa: F811
    files = {"/scan.pdf": (_file(tmp_path, PROSE, "", PROSE), "Fees")}
    crawls.run({"/": page("Home")}, files=files)
    reader(FakeDocling(pages=3), FakeOcr(down=True))
    assert update(extract=DOCLING).unreadable == [SCAN]
    assert "digital page 1" in texts(live) and "NarrativeText 2" not in texts(live)

    reader(FakeDocling(pages=3), FakeOcr())
    result = update(extract=DOCLING)
    assert result.unreadable == [] and result.changed == [SCAN]
    assert "NarrativeText 2" in texts(live)
    pages = [c.meta["page_start"] for c in _chunks(live) if c.canonical_url == SCAN]
    assert pages and pages[0] == 1

    reader(None)  # nothing is read again
    assert update(extract=DOCLING).changed == []


def test_a_file_stays_as_it_was_while_docling_is_down(  # noqa: F811
    crawls, update, live, reader, tmp_path  # noqa: F811
):
    crawls.run({"/": page("Home")}, files={"/scan.pdf": (_file(tmp_path, PROSE), "Fees")})
    reader(FakeDocling())
    update(extract=DOCLING)
    changed = {"/scan.pdf": (_file(tmp_path, PROSE, PROSE), "Fees")}
    crawls.run({"/": page("Home")}, files=changed)
    reader(lambda request: httpx.Response(503))
    assert update(extract=DOCLING).unreadable == [SCAN]
    assert "digital page 1" in texts(live)

    reader(FakeDocling(pages=2))
    assert update(extract=DOCLING).changed == [SCAN]
    assert "digital page 2" in texts(live)


def test_long_tables_keep_their_names_in_the_index(  # noqa: F811
    crawls, update, live, reader, tmp_path  # noqa: F811
):
    rows = [["Programme", "Fee"], *([f"Programme number {n}", str(1000 + n)] for n in range(150))]
    table = {**_table(*rows), "self_ref": "#/tables/0", "prov": [{"page_no": 1}]}
    document = {"tables": [table], "body": {"children": [{"$ref": "#/tables/0"}]}}
    crawls.run({"/": page("Home")}, files={"/scan.pdf": (_file(tmp_path, PROSE), "Fees")})
    reader(FakeDocling(document=document))
    update(extract=DOCLING)
    chunks = [c for c in _chunks(live) if c.canonical_url == SCAN]
    assert len(chunks) > 3
    assert all("| Programme | Fee |" in c.text and c.token_estimate <= 350 for c in chunks)
    assert all(any(f"| Programme number {n} | {1000 + n} |" in c.text for c in chunks)
               for n in range(150))
