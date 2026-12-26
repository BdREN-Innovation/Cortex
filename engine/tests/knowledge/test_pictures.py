"""From the page of a PDF to the source under an answer: its number, link and picture."""

from __future__ import annotations

import json

import fitz
import pytest

from engine.cli.main import main
from engine.contracts.answers import Citation
from engine.contracts.documents import Chunk
from engine.contracts.jsonio import read_jsonl
from engine.knowledge.documents import ExtractConfig
from engine.knowledge.pdf import join_pages
from engine.knowledge.retriever import _to_retrieved
from engine.knowledge.updater import update_index
from tests.knowledge.test_updater import BASE, SITE, Crawls, page

FILE = "/files/rules.pdf"
TOPICS = ("The admission of students", "The library and its hours", "The hostel seat rent")


def pdf(*texts: str) -> bytes:
    with fitz.open() as doc:
        for text in texts:
            sheet = doc.new_page()
            if text:
                sheet.insert_textbox(fitz.Rect(50, 50, 550, 800), text)
        return doc.tobytes()


@pytest.fixture
def data(tmp_path):
    texts = [f"{topic} is set by the rules in this part of the book. " * 12 for topic in TOPICS]
    # Page 2 is empty, so the library is on page 3.
    content = pdf(texts[0], "", *texts[1:])
    link = f'<a href="{FILE}">Rules of the university</a>'
    Crawls(tmp_path).run({"/": page("The university", link)}, files={FILE: (content, "Rules")})
    settings = {"site": SITE, "retrieval_mode": "sparse", "chunk": {"target_tokens": 100}}
    update_index(settings, ExtractConfig(min_text_chars=50), tmp_path)
    return tmp_path


def ask(data, question, *more):
    index = data / "index" / SITE / "live"
    return main(["--data-root", str(data), "ask", question, "--index", str(index), *more])


def test_a_source_names_the_page_and_links_to_it(data, capsys):
    assert ask(data, "What are the library hours?") == 0
    said = capsys.readouterr().out
    assert f"{BASE}{FILE}#page=3  (page 3)" in said
    assert "picture" not in said and not (data / "pictures").exists()
    # Its name as the website has it, and the page that lists it.
    assert "[1] Rules of the university\n" in said

    assert ask(data, "What is described in detail for students?") == 0
    assert "page" not in capsys.readouterr().out.split("Sources:")[1]


def test_a_picture_shows_that_page(data, capsys):
    for _ in range(2):  # the second time it is there already
        assert ask(data, "What is the hostel seat rent?", "--pictures") == 0
        (line,) = [x for x in capsys.readouterr().out.splitlines() if "picture:" in x]
        assert line.endswith("-v1-p4.jpg")
    (saved,) = (data / "pictures" / SITE).iterdir()
    assert line.split("picture: ")[1] == str(saved)
    picture = fitz.Pixmap(str(saved))
    assert max(picture.width, picture.height) == 1600


def test_an_answer_does_without_a_picture_that_cannot_be_drawn(data, capsys):
    for saved in (data / "sites").rglob("*.pdf"):
        saved.write_bytes(b"no longer a PDF")
    assert ask(data, "What is the hostel seat rent?", "--pictures") == 0
    said = capsys.readouterr().out
    assert "(page 4)" in said and "picture:" not in said


def test_an_index_made_by_hand_names_pages_and_answers_without_pictures(data, capsys):
    run = next((data / "sites" / SITE).glob("*/pages.jsonl")).parent
    docs, config = data / "docs.jsonl", data / "index.yaml"
    config.write_text(f"site: {SITE}\nretrieval_mode: sparse\n")
    root = ["--data-root", str(data)]
    assert main([*root, "extract", "--run", str(run), "--out", str(docs)]) == 0
    assert main([*root, "index", "--documents", str(docs), "--config", str(config)]) == 0
    index = capsys.readouterr().out.split("index -> ")[1].strip()

    question = "What is the hostel seat rent?"
    assert main([*root, "ask", question, "--index", index, "--pictures"]) == 0
    said = capsys.readouterr().out
    assert "#page=" in said and "picture:" not in said


def test_the_pictures_of_a_file_found_private_are_deleted(data):
    ask(data, "What is the hostel seat rent?", "--pictures")
    folder = data / "pictures" / SITE
    other = folder / "0123456789abcdef-v1-p1.jpg"
    other.write_bytes(b"")
    assert len(list(folder.iterdir())) == 2

    content = next((data / "sites").rglob("*.pdf")).read_bytes()
    crawls = Crawls(data)
    crawls.count = 1
    crawls.run({"/": page("The university")}, files={FILE: (content, "NOC for passport")})
    settings = {"site": SITE, "retrieval_mode": "sparse", "chunk": {"target_tokens": 100}}
    update = update_index(settings, ExtractConfig(min_text_chars=50), data)
    assert update.withheld == [BASE + FILE]
    assert list(folder.iterdir()) == [other]


def test_pages_are_counted_with_the_empty_ones():
    text, offsets = join_pages(["\n\n", " one", "", "two\n", "three"])
    assert text == "one\n\ntwo\n\nthree"
    assert [(text[at:].split()[0], number) for at, number in offsets] == [
        ("one", 2), ("two", 4), ("three", 5),
    ]
    assert join_pages(["", " "]) == ("", [])


def test_a_file_says_which_page_lists_it():
    def listed_on(**kwargs):
        chunk = Chunk("c", "d", "text", 0, "https://a.test/x", **kwargs)
        return _to_retrieved(chunk, 1.0).listed_on

    page = "https://a.test/forms"
    assert listed_on(section_path=[page], file_type="pdf") == page
    assert listed_on(section_path=["Forms"], file_type="docx", meta={"linked_from": [page]}) == page
    assert listed_on(section_path=["Forms"], file_type="pdf") == ""
    assert listed_on(section_path=[page], file_type="html") == ""


def _update(data, runs):
    crawls = Crawls(data)
    crawls.count = 1
    settings = {"site": SITE, "retrieval_mode": "sparse"}
    for pages, content, parent in runs:
        run = crawls.run(pages, files={FILE: (content, "")} if content else {})
        rows = [json.loads(line) for line in (run / "pages.jsonl").read_text().splitlines()]
        for row in rows:
            html = (run / row["content_path"]).read_text(errors="replace")
            row["document_links"] = [FILE] if FILE in html and row["url"] != BASE + FILE else []
            row["parent_url"] = parent
        (run / "pages.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        update = update_index(settings, ExtractConfig(min_text_chars=50), data)
        folder = data / "index" / SITE / "live" / update.generation
        docs = read_jsonl(folder / "documents.jsonl")
        yield update, next((d for d in docs if d["canonical_url"] == BASE + FILE), None)


def test_the_name_and_the_page_that_lists_it_go_together(tmp_path):
    content = pdf("The leave of the staff is set by the rules in this book. " * 9)
    home = page("The university", f'<a href="{FILE}">Study Leave Form 2026</a>')
    archive = page("The archive", f'<a href="{FILE}">Application for study leave</a>')
    both = {"/": home, "/archive": archive}
    runs = [
        (both, content, BASE + "/"),
        ({"/": home}, None, ""),  # a quick crawl
        (both, content, BASE + "/archive"),
        ({"/": page("The university"), "/archive": archive}, content, BASE + "/archive"),
    ]
    found = [(doc["title"], doc["section_path"][0]) for _, doc in _update(tmp_path, runs)]
    assert found == [("Study Leave Form 2026", BASE + "/")] * 3 + [
        ("Application for study leave", BASE + "/archive")
    ]


def test_a_name_can_tell_that_a_file_is_private(tmp_path):
    content = pdf("The office has read the letter and agrees with what it says. " * 9)
    card = f'<div><h3>NOC for passport of Somebody</h3><a href="{FILE}">Download</a></div>'
    ((update, doc),) = _update(tmp_path, [({"/": page("The university", card)}, content, "")])
    assert update.withheld == [BASE + FILE] and doc is None


def test_a_link_keeps_the_place_it_already_names():
    assert Citation("d", "c", "https://a.test/x.pdf", page_start=2).link.endswith("x.pdf#page=2")
    assert Citation("d", "c", "https://a.test/#/x", page_start=2).link == "https://a.test/#/x"
    assert Citation("d", "c", "https://a.test/x").link == "https://a.test/x"
