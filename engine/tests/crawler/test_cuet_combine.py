"""The combined CUET corpus holds both halves, labelled, and never half of it."""

from __future__ import annotations

import json

import pytest

from engine.contracts.documents import CleanDocument, content_hash, make_doc_id
from engine.contracts.jsonio import write_jsonl
from engine.crawler.cuet import combine
from engine.knowledge.chunking import chunk_document
from engine.knowledge.indexer import IndexConfig, build_index

SITE = "https://cuet.ac.bd"
STORE = "https://app.cuet.ac.bd/storage"
PDF, WORD = f"{STORE}/Notices/a.pdf", f"{STORE}/Downloads/b.doc"


def _doc(url: str, text: str, **extra) -> dict:
    fields = {"title": "disk_name", "section_path": [], "meta": {}, **extra}
    return CleanDocument(
        doc_id=make_doc_id(url),
        source_url=url,
        canonical_url=url,
        text=text,
        content_hash=content_hash(text),
        fetched_at="2026-09-10",
        **fields,
    ).__dict__


def _file_doc(url: str, text: str, title: str, category: str) -> dict:
    return _doc(url, text, meta={"title": title, "category": category})


@pytest.fixture
def corpus(tmp_path):
    (tmp_path / "_shards").mkdir()
    (tmp_path / "_files").mkdir()
    pages = [
        _doc(f"{SITE}/profile/faculty-member/x", "Designation: Professor"),
        _doc(f"{SITE}/news/1", "Same story"),
        _doc(f"{SITE}/news/2", "Same story"),
    ]
    (tmp_path / "_shards" / "academic.json").write_text(json.dumps({"documents": pages}))
    index = [
        {"url": PDF, "document_type": "notice", "downloaded": True, "linked_from": [f"{SITE}/n"]},
        {"url": WORD, "document_type": "download", "downloaded": True},
        {"url": f"{STORE}/c.pdf", "document_type": "notice", "downloaded": True},
        {"url": f"{STORE}/d.pdf", "document_type": "notice", "downloaded": False},
    ]
    (tmp_path / "_files" / "index.json").write_text(json.dumps(index))
    write_jsonl(
        tmp_path / "documents.jsonl",
        [
            _file_doc(PDF, "Leave order", "Leave of Prof. X", "Offices Orders/NOC"),
            _file_doc(WORD, "Loan form", "Loan form", "Downloads"),
        ],
    )
    return tmp_path


def _read(corpus) -> dict[str, dict]:
    lines = (corpus / combine.OUTPUT).read_text(encoding="utf-8").splitlines()
    return {row["canonical_url"]: row for row in map(json.loads, lines)}


def test_both_halves_are_present_and_labelled(corpus):
    combine.run(corpus)
    rows = _read(corpus)
    labels = {url: (r["file_type"], r["page_type"]) for url, r in rows.items()}
    assert labels == {
        f"{SITE}/profile/faculty-member/x": ("html", "profile"),
        f"{SITE}/news/1": ("html", "news"),
        PDF: ("pdf", "notice"),
        WORD: ("word", "download"),
    }
    assert {r["university_id"] for r in rows.values()} == {"cuet"}


def test_files_are_citable(corpus):
    combine.run(corpus)
    rows = _read(corpus)
    assert rows[PDF]["title"] == "Leave of Prof. X"
    assert rows[PDF]["section_path"] == ["Notices", "Offices Orders/NOC", "Leave of Prof. X"]
    assert rows[PDF]["meta"]["linked_from"] == [f"{SITE}/n"]
    assert rows[WORD]["section_path"] == ["Downloads", "Loan form"]


def test_a_files_date_reaches_its_passages(corpus):
    index = json.loads((corpus / "_files" / "index.json").read_text())
    index[0]["published_date"] = "2019-03-01"
    (corpus / "_files" / "index.json").write_text(json.dumps(index))
    combine.run(corpus)
    chunks = chunk_document(CleanDocument.from_dict(_read(corpus)[PDF]))
    assert chunks and {c.published for c in chunks} == {"2019-03-01"}


@pytest.mark.parametrize("days, expected", [
    (("2019-03-01", "2026-12-20"), "2026-12-20"),
    (("2019-03-01", ""), ""),
])
def test_a_text_posted_twice_is_as_new_as_its_newest_copy(days, expected):
    docs = [
        CleanDocument.from_dict(_doc(f"{SITE}/{n}", "Same", meta={"published": day}))
        for n, day in enumerate(days)
    ]
    (kept,), _ = combine._drop_duplicates(docs)
    assert kept.meta["published"] == expected


def test_report_accounts_for_everything_left_out(corpus):
    report = combine.run(corpus)
    assert report["files_without_text_by_reason"] == {"no extracted text": 1, "not downloaded": 1}
    assert report["duplicates_dropped"] == [
        {"url": f"{SITE}/news/2", "same_text_as": f"{SITE}/news/1"}
    ]
    assert _read(corpus)[f"{SITE}/news/1"]["meta"]["also_at"] == [f"{SITE}/news/2"]


def test_refuses_when_merge_has_replaced_the_file_text(corpus):
    write_jsonl(corpus / "documents.jsonl", [_doc(f"{SITE}/news/1", "Same story")])
    with pytest.raises(combine.MissingFileTextError, match="git restore"):
        combine.run(corpus)
    assert not (corpus / combine.OUTPUT).exists()


def test_same_input_gives_the_same_bytes(corpus):
    combine.run(corpus)
    first = (corpus / combine.OUTPUT).read_bytes()
    combine.run(corpus)
    assert (corpus / combine.OUTPUT).read_bytes() == first


@pytest.mark.parametrize(
    "path, section, expected",
    [
        ("", "home", "home"),
        ("/student/organization/asce", "home", "organization"),
        ("/student/undergraduate-student", "admission", "admission"),
        ("/news/3", "alumni", "alumni"),
        ("/something-new", "", "other"),
    ],
)
def test_page_type(path, section, expected):
    assert combine.page_type_for(SITE + path, section) == expected


def test_unknown_labels_are_invalid():
    doc = CleanDocument.from_dict(_doc(SITE, "text"))
    assert doc.validate() == []
    doc.file_type, doc.page_type = "floppy", "gossip"
    assert len(doc.validate()) == 2


def test_labels_reach_the_chunks(corpus):
    combine.run(corpus)
    chunk = chunk_document(CleanDocument.from_dict(_read(corpus)[PDF]))[0]
    assert (chunk.file_type, chunk.page_type) == ("pdf", "notice")


def test_index_refuses_another_universitys_documents(corpus):
    combine.run(corpus)
    with pytest.raises(ValueError, match="belongs to 'cuet', not 'bubt'"):
        build_index(corpus / combine.OUTPUT, out_root=corpus, config=IndexConfig(site="bubt"))


MENU = "- [NOC](/notices/noc)\n\n[CUET Logo](/)\n\n- Facilities\n\n[CUET Logo](/)\n\n"
FOOTER = "\n\n### Academic\n\n- [Academic Calendars](/a)\n\n© 2025 CUET"


def _page(path: str, text: str, title: str, source: str = "browser") -> CleanDocument:
    return combine._label_page(_doc(SITE + path, text, title=title, meta={"source": source}))


def test_menus_are_removed_and_the_page_is_named():
    body = (
        "# Physics\n\n##### Departmental Menu\n\n- [Home](/x)\n\n Menu\n\n## Programmes\n\nMPhil."
    )
    page = _page("/department/Physics/academic/postgraduate", MENU + body + FOOTER, "postgraduate")
    assert page.text == "# Physics\n\n\n## Programmes\n\nMPhil."
    assert page.title == "Physics: postgraduate programme"
    assert page.content_hash == content_hash(page.text)


def test_latest_news_is_kept_only_where_it_belongs():
    news = "\n\n## News & Media\n\n- 2026-09-01"
    assert "2026" not in _page("/admission", MENU + "Apply." + news + FOOTER, "Admission").text
    assert "2026" in _page("/news-events", MENU + "Apply." + news + FOOTER, "News").text


def test_profile_filler_about_cse_is_removed():
    filler = (
        "## Research\n\n- Journal Paper - journal-paper,\n\nThe faculty members of the CSE Dept. "
        "publish a lot.\n\n- Mou - mou\n- Articles\n\n"
    )
    page = _page("/profile/faculty-member/x", f"# X\n\n{filler}## Courses\n\n- CE-206", "X", "api")
    assert page.text == "# X\n\n## Courses\n\n- CE-206"


def test_a_page_with_only_a_placeholder_has_no_text():
    body = "# Physics\n\n### Academic Curriculam data is in Progress!"
    assert _page("/department/Physics/academic/undergraduate", MENU + body + FOOTER, "u").text == ""


NOC_TEXT = (
    "অনাপত্তি (NOC) আন্তর্জাতিক পাসপোর্ট Example Person 01/01/2000 জাতীয় পরিচয়পত্র 0000000000"
)
GIBBERISH = "RqrrEr to rfi Re fcrF qqlPle ccl qrq qrqr str ffd cqft Elrf qrfuls klD sdE" * 2
LETTER = "The registrar of the university has no objection to the use of the hall in May. " * 2


@pytest.mark.parametrize(
    "title, text, withheld",
    [
        ("NOC for X", NOC_TEXT, True),
        ("General notice", NOC_TEXT, True),
        ("NOC for X", GIBBERISH, True),
        ("NOC for the hall", LETTER, False),
        ("Application for a security pass", "NID or passport number: ....", False),
        ("Leave order of X", "Released to study in Canada.", False),
    ],
)
def test_passport_nocs_are_withheld(corpus, title, text, withheld):
    write_jsonl(corpus / "documents.jsonl", [_file_doc(PDF, text, title, "Offices Orders/NOC")])
    report = combine.run(corpus)
    assert (PDF in report["passport_nocs_withheld"]) is withheld
    assert (PDF in _read(corpus)) is not withheld
    assert PDF not in [row["url"] for row in report["files_without_text"]]


def test_file_list_skips_nocs_and_a_newer_reading_is_titled_from_the_site(corpus):
    found = [
        {"url": PDF, "title": "Exam routine", "category": "Notice", "published_date": "2026-01-02"},
        {"url": WORD, "title": "NOC for X"},
    ]
    (corpus / "_shards" / "files.json").write_text(json.dumps({"found_files": found}))
    index = json.loads((corpus / "_files" / "index.json").read_text())
    for name, record in zip(("a.pdf", "b.doc"), index):
        record["local"] = f"_files/{name}"
        (corpus / "_files" / name).write_bytes(b"x")
    (corpus / "_files" / "index.json").write_text(json.dumps(index))

    assert combine.write_file_list(corpus) == {"files": 1, "nocs_skipped": 1, "not_here": 2}
    page = json.loads((corpus / "_files" / "pages.jsonl").read_text())
    assert page["url"] == PDF and page["content_path"] == "a.pdf"

    write_jsonl(corpus / combine.REREAD_FILES, [_doc(PDF, "Read again", meta=page["meta"])])
    report = combine.run(corpus)
    row = _read(corpus)[PDF]
    assert (row["text"], row["title"]) == ("Read again", "Exam routine")
    assert row["meta"]["published_date"] == "2026-01-02"
    assert report["passport_nocs_withheld"] == [WORD]


def test_it_says_when_only_the_older_text_of_the_files_is_there(corpus, caplog):
    combine.run(corpus)
    assert f"no {combine.REREAD_FILES}" in caplog.text
    caplog.clear()
    write_jsonl(corpus / combine.REREAD_FILES, [_doc(PDF, "Read again")])
    combine.run(corpus)
    assert combine.REREAD_FILES not in caplog.text


def test_a_file_the_index_marks_as_withheld_is_left_out(corpus, tmp_path):
    path = tmp_path / "_files" / "index.json"
    index = json.loads(path.read_text())
    index[0] |= {"withheld": "privacy", "downloaded": False}
    path.write_text(json.dumps(index))
    combine.run(tmp_path)
    text = (tmp_path / "documents.combined.jsonl").read_text()
    assert PDF not in text and WORD in text
