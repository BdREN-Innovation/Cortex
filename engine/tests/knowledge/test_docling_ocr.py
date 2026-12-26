"""Digital pages go to Docling, scanned and garbled ones to the local OCR model."""

from __future__ import annotations

import json
import re

import fitz
import httpx
import pytest

from engine.contracts.documents import CleanDocument, content_hash
from engine.knowledge import docling, office
from engine.knowledge.chunking import ChunkConfig, chunk_document
from engine.knowledge.docling import (
    to_elements,
    DoclingClient,
    DoclingError,
    DoclingParser,
    check_english,
    needs_ocr,
)
from engine.knowledge.documents import ExtractConfig, extract_documents
from engine.knowledge.elements import Element, clean_text, is_legacy_bangla
from engine.knowledge.ocr import OcrClient
from engine.knowledge.parsers import build_parser

PROSE = "The fee for the programme is payable to the registrar at the start of the term."
LEGACY = "PÆMÖvg cÖ‡KŠkj I cÖhyw³ wek¦we`¨vjq iwR÷ªvi Kvh©vjq weÁwß"


def _pdf(path, pages):
    with fitz.open() as pdf:
        for text in pages:
            pdf.new_page().insert_text((40, 60), text)
        pdf.save(path)
    return path


def _text(ref, text, page, label="text"):
    return {"self_ref": ref, "label": label, "text": text, "prov": [{"page_no": page}]}


def _cell(text, r, c):
    return {"text": text, "start_row_offset_idx": r, "start_col_offset_idx": c}


class FakeDocling:
    """docling-serve: pending once, then a heading and a sentence for each page."""

    def __init__(self, pages=1, status="success", document=None):
        self.pages, self.status, self.document = pages, status, document
        self.forms, self.polls = [], 0

    def __call__(self, request):
        assert request.headers["X-Api-Key"] == "k"
        path = request.url.path
        if path.endswith("/async"):
            self.forms.append(request.read().decode("latin-1"))
            return httpx.Response(200, json={"task_id": "t"})
        if "/poll/" in path:
            self.polls += 1
            state = "started" if self.polls == 1 else self.status
            return httpx.Response(200, json={"task_status": state})
        errors = [] if self.status == "success" else [{"error_message": "broken file"}]
        return httpx.Response(
            200, json={"document": {"json_content": self.document or self._doc()}, "errors": errors}
        )

    def _doc(self):
        texts = []
        for page in range(1, self.pages + 1):
            n = len(texts)
            texts.append(_text(f"#/texts/{n}", f"Section {page}", page, "section_header"))
            texts.append(_text(f"#/texts/{n + 1}", f"digital page {page}", page))
        return {"texts": texts, "body": {"children": [{"$ref": t["self_ref"]} for t in texts]}}


class FakeOcr:
    """The gateway: reads whichever pages were asked for."""

    def __init__(self, fail=(), busy=0, down=False):
        self.fail, self.busy, self.down, self.asked = set(fail), busy, down, []

    def __call__(self, request):
        assert request.headers["Authorization"] == "Bearer o"
        if self.down:
            return httpx.Response(503)
        if request.method == "POST":
            if self.busy:
                self.busy -= 1
                return httpx.Response(429, headers={"Retry-After": "0"})
            body = request.read().decode("latin-1")
            spec = re.search(r'name="pages"\r\n\r\n([\d,]+)', body)[1]
            self.asked.append([int(n) for n in spec.split(",")])
            return httpx.Response(202, json={"id": "d"})
        if request.method == "DELETE":
            return httpx.Response(204)
        if not request.url.path.endswith("/result"):
            return httpx.Response(200, json={"state": "done"})
        pages = self.asked[-1]
        html = "<table><tr><th colspan=2>Fee</th></tr><tr><td>BSc</td><td>৫০০</td></tr></table>"
        elements = [
            {"type": kind, "text": f"{kind} {n}", "metadata": {"page_number": n, **extra}}
            for n in pages
            if n not in self.fail
            for kind, extra in (
                ("Header", {}),
                ("NarrativeText", {}),
                ("Table", {"text_as_html": html}),
                ("Footer", {}),
            )
        ]
        details = [{"number": n, **({"error": "loop"} if n in self.fail else {})} for n in pages]
        return httpx.Response(200, json={"elements": elements, "page_details": details})


def _parser(fake_docling, fake_ocr=None):
    transport = httpx.MockTransport
    ocr = fake_ocr and OcrClient(
        "http://ocr.test", "o", poll_seconds=0, transport=transport(fake_ocr)
    )
    return DoclingParser(
        DoclingClient("http://d.test", "k", poll_seconds=0, transport=transport(fake_docling)), ocr
    )


def test_each_page_goes_to_the_right_reader(tmp_path):
    fake_docling, fake_ocr = FakeDocling(pages=3), FakeOcr(busy=1)
    parsed = _parser(fake_docling, fake_ocr)(_pdf(tmp_path / "a.pdf", [PROSE, "", PROSE]))

    assert fake_ocr.asked == [[2]]
    assert re.search(r'name="do_ocr"\r\n\r\nfalse', fake_docling.forms[0])
    text = parsed["text"]
    order = ["## Section 1", "digital page 1", "NarrativeText 2", "| BSc | ৫০০ |", "## Section 3"]
    assert [text.index(part) for part in order] == sorted(text.index(part) for part in order)
    assert "digital page 2" not in text and "Header 2" not in text and "Footer" not in text
    assert parsed["ocr_used"] and parsed["unread_pages"] == []
    for offset, page in parsed["page_offsets"]:
        expected = "NarrativeText 2" if page == 2 else f"## Section {page}"
        assert text[offset:].startswith(expected)


def test_a_full_scan_skips_docling_and_keeps_its_letterhead(tmp_path):
    fake_docling = FakeDocling()
    parsed = _parser(fake_docling, FakeOcr())(_pdf(tmp_path / "a.pdf", [""]))
    assert fake_docling.forms == []
    assert parsed["text"].startswith("Header 1")


@pytest.mark.parametrize("ocr, unread", [(None, [2]), (FakeOcr(fail=[2]), [2])])
def test_unread_pages_are_reported_and_the_rest_kept(tmp_path, ocr, unread):
    parsed = _parser(FakeDocling(pages=2), ocr)(_pdf(tmp_path / "a.pdf", [PROSE, ""]))
    assert parsed["unread_pages"] == unread
    assert "digital page 1" in parsed["text"] and not parsed["ocr_used"]


def test_ocr_being_down_does_not_lose_digital_pages(tmp_path):
    parsed = _parser(FakeDocling(pages=2), FakeOcr(down=True))(
        _pdf(tmp_path / "a.pdf", [PROSE, ""])
    )
    assert parsed["unread_pages"] == [2] and "digital page 1" in parsed["text"]


def test_long_pdfs_are_sent_in_ranges(tmp_path, monkeypatch):
    monkeypatch.setattr(docling, "PAGES_PER_TASK", 2)
    fake = FakeDocling(pages=3)
    _parser(fake)(_pdf(tmp_path / "a.pdf", [PROSE] * 3))
    ranges = [re.findall(r'name="page_range"\r\n\r\n(\d+)', form) for form in fake.forms]
    assert ranges == [["1", "2"], ["3", "3"]]


def test_docling_failure_names_the_reason(tmp_path):
    with pytest.raises(DoclingError, match="broken file"):
        _parser(FakeDocling(status="failure"))(_pdf(tmp_path / "a.pdf", [PROSE]))


def test_word_tables_reach_the_text(tmp_path):
    merged = _cell("Fees", 0, 0)
    grid = [[merged, merged], [_cell("BSc", 1, 0), _cell("500", 1, 1)]]
    table = {"self_ref": "#/tables/0", "label": "table", "data": {"grid": grid}}
    fake = FakeDocling(document={"tables": [table], "body": {"children": [{"$ref": "#/tables/0"}]}})
    path = tmp_path / "a.docx"
    path.write_bytes(b"x")
    assert _parser(fake)(path)["text"] == "| Fees | Fees |\n| --- | --- |\n| BSc | 500 |"


def test_word_in_an_old_font_is_not_used(tmp_path):
    doc = {
        "texts": [_text("#/texts/0", LEGACY, 1)],
        "body": {"children": [{"$ref": "#/texts/0"}]},
    }
    path = tmp_path / "a.docx"
    path.write_bytes(b"x")
    parsed = _parser(FakeDocling(document=doc))(path)
    assert parsed["empty"] and parsed["unread_reason"] == "legacy_font"


@pytest.mark.parametrize(
    "text, expected",
    [
        (PROSE, False),
        ("CamScanner", True),
        (LEGACY * 2, True),
        ("চট্টগ্রাম প্রকৌশল ও প্রযুক্তি বিশ্ববিদ্যালয়ের ভর্তি বিজ্ঞপ্তি " * 3, False),
    ],
)
def test_needs_ocr(text, expected):
    assert needs_ocr(text) is expected


SCANNER_BANGLA = "RqrrEr to rfi Re fcrF qqlPle ccl qrq qrqr str ffd cqft Elrf qrfuls klD sdE"


def _scan_with_text(path, text):
    """A page-sized picture with a scanner's text layer over it."""
    with fitz.open() as pdf:
        page = pdf.new_page()
        picture = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 10, 14), False)
        picture.clear_with(255)
        page.insert_image(page.rect, pixmap=picture, keep_proportion=False)
        page.insert_text((40, 60), text)
        pdf.save(path)
    return path


def test_a_scanners_own_text_is_replaced_by_ocr(tmp_path):
    fake_ocr = FakeOcr()
    _parser(FakeDocling(), fake_ocr)(_scan_with_text(tmp_path / "a.pdf", PROSE))
    assert fake_ocr.asked == [[1]]


@pytest.mark.parametrize("text, unread", [(PROSE, []), (SCANNER_BANGLA, [1])])
def test_without_ocr_only_legible_scanner_text_is_kept(tmp_path, text, unread):
    parsed = _parser(FakeDocling())(_scan_with_text(tmp_path / "a.pdf", text))
    assert parsed["unread_pages"] == unread


ENGLISH_SCAN = "The library reading room will stay open until ten at night during the exams."
BANGLA_SCAN = (
    "8//8 (NOC)TRR可O()T 52-8081 ：，，-808 /G-2/0-e/8， 21可 RRR G G GOGRG T.R 1 Website: www"
)


class FakeRapid(FakeDocling):
    """Docling as above, but asked to read pictures it gives each page's `scans` text."""

    def __init__(self, scans, **kwargs):
        super().__init__(**kwargs)
        self.scans, self.ranges = scans, []

    def _doc(self):
        form = self.forms[-1]
        if not re.search(r'name="force_ocr"\r\n\r\ntrue', form):
            return super()._doc()
        first, last = map(int, re.findall(r'name="page_range"\r\n\r\n(\d+)', form))
        self.ranges.append((first, last))
        assert re.search(r'name="ocr_preset"\r\n\r\nrapidocr', form)
        texts = [
            _text(f"#/texts/{n}", self.scans[n], n)
            for n in range(first, last + 1)
            if self.scans.get(n)
        ]
        return {"texts": texts, "body": {"children": [{"$ref": t["self_ref"]} for t in texts]}}


def _rapid(fake, fake_ocr=None):
    parser = _parser(fake, fake_ocr)
    parser.rapidocr = True
    return parser


def test_rapidocr_reads_english_scans_and_lists_the_rest(tmp_path):
    fake = FakeRapid({2: ENGLISH_SCAN, 3: BANGLA_SCAN, 5: ""}, pages=5)
    pdf = _pdf(tmp_path / "a.pdf", [PROSE, "", "", PROSE, ""])
    parsed = _rapid(fake)(pdf)
    assert fake.ranges == [(2, 3), (5, 5)]
    assert ENGLISH_SCAN in parsed["text"] and "可" not in parsed["text"]
    assert parsed["text"].index("page 1") < parsed["text"].index("library")
    assert parsed["text"].index("library") < parsed["text"].index("page 4")
    assert parsed["ocr_pages"] == [2] and parsed["unread_pages"] == [3, 5]
    assert parsed["unread_by_reason"] == {"needs_bangla_ocr": [3], "no_text": [5]}


def test_the_ocr_model_gets_only_what_rapidocr_could_not_read(tmp_path):
    fake_ocr = FakeOcr()
    parser = _rapid(FakeRapid({1: ENGLISH_SCAN, 2: BANGLA_SCAN}), fake_ocr)
    parsed = parser(_pdf(tmp_path / "a.pdf", ["", ""]))
    assert fake_ocr.asked == [[2]]
    assert parsed["unread_pages"] == [] and "NarrativeText 2" in parsed["text"]


def test_a_rapidocr_failure_is_reported_as_one(tmp_path):
    parsed = _rapid(FakeRapid({}, status="failure"))(_pdf(tmp_path / "a.pdf", [""]))
    assert parsed["unread_by_reason"] == {"ocr_failed": [1]} and parsed["empty"]


def test_scrambled_lines_are_left_out_of_a_readable_page():
    elements = [
        Element("heading", text="可OPRo DT-808，RC7T"),
        Element("text", text=ENGLISH_SCAN),
        Element("text", text="3. These e  r ser   r e s e  r or r s  tng rules of higher studies."),
        Element("text", text="Date:20/08/2026"),
    ]
    kept, reason = check_english(elements)
    assert [e.text for e in kept] == [ENGLISH_SCAN, "Date:20/08/2026"] and reason == ""


def test_bangla_cleanup():
    assert clean_text("খ ু লবে  ক ি") == "খুলবে কি"
    assert is_legacy_bangla(LEGACY)
    assert not is_legacy_bangla("“Smart” quotes – and dashes… are fine")


def test_parser_settings_are_checked_up_front(monkeypatch):
    for name in ("DOCLING_URL", "DOCLING_API_KEY", "OCR_URL", "OCR_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError, match="DOCLING_URL"):
        build_parser("docling")
    monkeypatch.setenv("DOCLING_URL", "http://d.test")
    monkeypatch.setenv("DOCLING_API_KEY", "k")
    assert build_parser("docling-rapidocr").rapidocr and not build_parser("docling").rapidocr
    with pytest.raises(ValueError, match="Unknown parser"):
        build_parser("magic")


def test_missing_libreoffice_is_explained(monkeypatch, tmp_path):
    monkeypatch.setattr(office.shutil, "which", lambda _: None)
    monkeypatch.setattr(office, "_INSTALLED_AT", ())
    with pytest.raises(RuntimeError, match="LibreOffice is needed"):
        _parser(FakeDocling())(tmp_path / "a.doc")


def test_extract_uses_the_parser_and_chunks_know_their_pages(tmp_path, monkeypatch):
    (tmp_path / "raw").mkdir()
    _pdf(tmp_path / "raw" / "a.pdf", [PROSE, "", PROSE])
    url = "https://x.test/a.pdf"
    page = dict(page_id="p", url=url, canonical_url=url, status=200, fetched_at="2026-12-24")
    page |= {"content_type": "application/pdf", "content_path": "raw/a.pdf"}
    (tmp_path / "pages.jsonl").write_text(json.dumps(page) + "\n")
    parser = _parser(FakeDocling(pages=3))
    monkeypatch.setattr(DoclingParser, "from_env", classmethod(lambda cls, rapidocr: parser))

    out = extract_documents(tmp_path, ExtractConfig(parser="docling", min_text_chars=10))
    doc = CleanDocument.from_dict(json.loads(out.read_text(encoding="utf-8")))
    assert doc.meta["unread_pages"] == [2]
    unread = json.loads((tmp_path / "documents.unread.json").read_text())
    assert unread == [{"url": url, "path": "raw/a.pdf", "pages": {"no_ocr": [2]}}]
    chunks = chunk_document(doc, ChunkConfig(target_tokens=8, overlap_tokens=0, min_tokens=1))
    assert {(c.meta["page_start"], c.meta["page_end"]) for c in chunks} == {(1, 1), (3, 3)}
    assert "page_offsets" not in chunks[0].meta


def test_documents_without_pages_chunk_as_before():
    doc = CleanDocument("d", "u", "u", "t", PROSE, content_hash(PROSE), "now", meta={"a": 1})
    assert chunk_document(doc)[0].meta == {"a": 1}



def _table(*rows):
    grid = [[_cell(text, r, c) for c, text in enumerate(row)] for r, row in enumerate(rows)]
    return {"label": "table", "data": {"grid": grid}}


def _workbook(**sheets):
    doc = {"groups": [], "tables": [], "body": {"children": []}}
    for name, (layer, tables) in sheets.items():
        children = []
        for table in tables:
            ref = f"#/tables/{len(doc['tables'])}"
            doc["tables"].append({**table, "self_ref": ref, "content_layer": layer})
            children.append({"$ref": ref})
        ref = f"#/groups/{len(doc['groups'])}"
        doc["groups"].append(
            {"self_ref": ref, "label": "sheet", "name": name, "content_layer": layer,
             "children": children}
        )
        doc["body"]["children"].append({"$ref": ref})
    return doc


def _outline(doc):
    return [e.text if e.kind != "table" else e.rows[0][1] for e in to_elements(doc)]


FEES = _table(["Dept", "Fee"], ["CSE", "100"])
SEATS = _table(["Dept", "Seats"], ["CSE", "120"])


def test_a_workbook_names_its_sheet_and_list_and_hides_hidden_sheets():
    doc = _workbook(
        Evening=("body", [_table(["Fees 2026"]), FEES]), Draft=("invisible", [SEATS]), Day=("body", [SEATS])
    )
    assert _outline(doc) == ["Evening – Fees 2026", "Fee", "Day", "Seats"]


def test_a_list_without_a_title_is_not_under_the_one_before():
    doc = _workbook(S=("body", [_table(["Fees 2026"]), FEES, SEATS]))
    assert _outline(doc) == ["S – Fees 2026", "Fee", "S", "Seats"]
    doc = _workbook(S=("body", [_table(["Fees 2026"]), FEES, _table(["Seats 2026"]), SEATS]))
    assert _outline(doc) == ["S – Fees 2026", "Fee", "S – Seats 2026", "Seats"]


def test_a_note_or_a_long_list_is_not_a_title():
    doc = _workbook(S=("body", [FEES, _table(["Note: not refundable"]), SEATS]))
    assert _outline(doc) == ["S", "Fee", "Note: not refundable", "Seats"]

    names = _table(*([f"Teacher {n}"] for n in range(60)))
    assert _outline(_workbook(S=("body", [names, FEES])))[1:-1] == [f"Teacher {n}" for n in range(60)]
    long = "All fees are in taka and may be changed by the syndicate. " * 4
    assert _outline(_workbook(S=("body", [_table([long]), FEES]))) == ["S", long.strip(), "Fee"]


def test_a_total_or_signature_row_is_not_the_title_of_the_next_list():
    for foot in (["Total", "2500"], ["Dean", "Registrar"], ["2500"]):
        doc = _workbook(S=("body", [FEES, _table(foot), SEATS]))
        assert _outline(doc) == ["S", "Fee", " | ".join(foot), "Seats"]


def test_a_title_belongs_to_the_list_in_its_own_columns():
    def at(table, left, right):
        return {**table, "prov": [{"page_no": 1, "bbox": {"l": left, "r": right, "t": 0, "b": 1}}]}

    tables = [
        at(_table(["CSE"]), 0, 1), at(_table(["EEE"]), 4, 5), at(FEES, 0, 2), at(SEATS, 4, 6)
    ]
    assert _outline(_workbook(S=("body", tables))) == ["S", "EEE", "S – CSE", "Fee", "S", "Seats"]
