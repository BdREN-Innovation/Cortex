"""Chunks that fit the embedding model, and table rows that make sense alone."""

from __future__ import annotations

import re

import pytest
from bs4 import BeautifulSoup

from engine.contracts.documents import CleanDocument, content_hash
from engine.knowledge.chunking import ChunkConfig, chunk_document, estimate_tokens
from engine.knowledge.extraction import extract, read_table, rows_to_markdown
from engine.knowledge.indexer import IndexConfig
from engine.knowledge.parsers import parse_docx
from engine.knowledge.tables import docling_grid, flatten


def document(text: str, **meta) -> CleanDocument:
    return CleanDocument(
        doc_id="d", source_url="u", canonical_url="u", title="t", text=text,
        content_hash=content_hash(text), fetched_at="", meta=meta,
    )


def table(html: str) -> tuple[list[str], list[list[str]]]:
    return read_table(BeautifulSoup(f"<table>{html}</table>", "html.parser").table)


def row(*cells: str, tag: str = "td") -> str:
    return "<tr>" + "".join(f"<{tag}>{cell}</{tag}>" for cell in cells) + "</tr>"


FEES = [["Programme", "Fees – Theory", "Fees – Lab"]] + [
    [f"Programme {n}", str(1000 + n), str(5000 + n)] for n in range(150)
]


# ── Cutting ────────────────────────────────────────────────────────────────


def test_every_part_of_a_table_starts_with_the_column_names():
    chunks = chunk_document(document("## Tuition\n\n" + rows_to_markdown(FEES)))

    assert len(chunks) > 3
    for chunk in chunks:
        assert chunk.text.startswith("Tuition\n| Programme | Fees – Theory | Fees – Lab |\n| ---")
        assert estimate_tokens(chunk.text) <= 350
    rows = [r for c in chunks for r in re.findall(r"^\| Programme \d.*", c.text, re.M)]
    assert rows == rows_to_markdown(FEES).split("\n")[2:]


def test_a_row_too_long_for_a_chunk_keeps_its_names_and_its_label():
    names = ["Day", *(f"Period {n}" for n in range(60))]
    days = [[day, *(f"{day} class {n}" for n in range(60))] for day in ("Sunday", "Monday")]
    chunks = chunk_document(document(rows_to_markdown([names, *days])))

    text = "\n".join(c.text for c in chunks)
    for day in ("Sunday", "Monday"):
        for n in range(60):
            assert f"Period {n}: {day} class {n}" in text
    lines = [line for c in chunks for line in c.text.split("\n") if line]
    assert all(re.match(r"Day: (Sunday|Monday); ", line) for line in lines)
    assert max(estimate_tokens(c.text) for c in chunks) <= 350


def test_two_tables_with_no_line_between_stay_apart():
    first, second = rows_to_markdown([["A", "B"], ["1", "-"]]), rows_to_markdown([["C", "D"], ["3", "4"]])
    big = rows_to_markdown([["C", "D"], *([str(n), "x"] for n in range(200))])

    assert chunk_document(document(f"{first}\n{second}"))[0].text.count("---") == 4
    chunks = chunk_document(document(f"{first}\n{big}"))
    assert all("| C | D |" in c.text for c in chunks[1:])
    assert all("| A | B |" not in c.text for c in chunks[1:])


def test_a_table_that_only_lays_out_the_page_becomes_text():
    story = "She studied in Chattogram and has taught here ever since. " * 60
    chunks = chunk_document(document(f"| {story}| x |\n| --- | --- |\n| y | z |"))

    assert "|" not in "".join(c.text for c in chunks)
    assert max(estimate_tokens(c.text) for c in chunks) <= 350


@pytest.mark.parametrize(
    "text",
    [
        "The library opens at nine. " * 300,
        "শিক্ষার্থীদের ভর্তি পরীক্ষার সময়সূচি প্রকাশ করা হয়েছে। " * 200,
        "x" * 9000,
        "\n".join(f"Line {n} of a page without blank lines" for n in range(400)),
    ],
)
def test_no_chunk_is_over_the_limit_and_no_text_is_lost(text):
    chunks = chunk_document(document(text), ChunkConfig(target_tokens=100))

    assert len(chunks) > 1
    assert max(estimate_tokens(c.text) for c in chunks) <= 100
    assert re.sub(r"\s", "", "".join(c.text for c in chunks)) == re.sub(r"\s", "", text)


def test_text_is_not_escaped_or_changed():
    text = "Mail a_b@cuet.ac.bd & see <Form-1> *today*\n| not a table"
    assert chunk_document(document(text))[0].text == text


def test_a_chunk_names_its_pages():
    pages = ["First page. " * 60, "Second page. " * 60, "Third page. " * 60]
    text, offsets = "", []
    for number, page in enumerate(pages, 1):
        offsets.append([len(text), number])
        text += page.strip() + "\n\n"
    chunks = chunk_document(document(text, page_offsets=offsets, a=1), ChunkConfig(200))

    assert chunks[0].meta == {"a": 1, "page_start": 1, "page_end": 1}
    assert chunks[-1].meta["page_end"] == 3
    for chunk in chunks:
        for number, word in enumerate(("First", "Second", "Third"), 1):
            inside = chunk.meta["page_start"] <= number <= chunk.meta["page_end"]
            assert (word in chunk.text) == inside


def test_a_small_piece_joins_the_one_before():
    text = "## One\n\n" + "Some words here. " * 20 + "\n\n## Two\n\nShort."
    (chunk,) = chunk_document(document(text))
    assert chunk.text.endswith("Two\nShort.")


def test_empty_text_gives_nothing():
    assert chunk_document(document(" \n ")) == []


def test_the_estimate_counts_bangla_and_numbers_in_full():
    # Real counts from the tokenizer of Cohere's multilingual model: 14 and 26.
    assert 10 <= estimate_tokens("চট্টগ্রাম প্রকৌশল ও প্রযুক্তি বিশ্ববিদ্যালয়") <= 30
    assert 18 <= estimate_tokens("| CSE | 120 | 45000 | 2026-01-15 |") <= 34


def test_the_tokenizer_follows_the_embedding_model():
    model = {"embedding_model": "embed-multilingual-v3.0"}
    assert IndexConfig.from_dict(model).chunk.tokenizer == "FacebookAI/xlm-roberta-base"
    assert IndexConfig.from_dict({"embedding_model": "voyage-3"}).chunk.tokenizer == ""
    assert IndexConfig.from_dict({**model, "retrieval_mode": "sparse"}).chunk.tokenizer == ""
    assert IndexConfig.from_dict({**model, "chunk": {"tokenizer": "a/b"}}).chunk.tokenizer == "a/b"


# ── Headings over several rows ─────────────────────────────────────────────

TWO_ROWS = (
    '<tr><th rowspan="2">Programme</th><th colspan="2">Fees</th></tr>'
    + row("Theory", "Lab", tag="th") + row("CSE", "10", "20")
)


def test_headings_over_two_rows_become_one_name_for_each_column():
    expected = [["Programme", "Fees – Theory", "Fees – Lab"], ["CSE", "10", "20"]]
    assert table(TWO_ROWS) == ([], expected)
    # The same without <th>: the merged cells say it.
    assert table(TWO_ROWS.replace("th", "td")) == ([], expected)


def test_a_heading_over_several_columns_does_not_swallow_the_first_row():
    html = '<tr><td>Year</td><td colspan="2">Seats</td></tr>' + row("2025", "60", "70") * 2
    assert table(html)[1][0] == ["Year", "Seats", "Seats"]


def test_a_merged_label_is_repeated_on_each_of_its_rows():
    html = row("Faculty", "Dept") + '<tr><td rowspan="2">EEE</td><td>CSE</td></tr>' + row("ETE")
    assert table(html)[1] == [["Faculty", "Dept"], ["EEE", "CSE"], ["EEE", "ETE"]]


def test_a_section_name_under_the_headings_is_not_part_of_them():
    html = (
        '<tr><td>No.</td><td colspan="2">Course</td></tr><tr><td colspan="3">THEORY</td></tr>'
        + row("1", "PHY", "Optics") + '<tr><td colspan="3">LAB</td></tr>' + row("2", "CHEM", "Lab")
    )
    assert table(html)[1][:2] == [["No.", "Course", "Course"], ["THEORY", "", ""]]


def test_the_first_row_of_data_is_not_a_heading():
    html = '<tr><td>Day</td><td colspan="2">Morning</td></tr>' + row("Sunday", "Physics", "Art")
    assert table(html + row("Monday", "Math", "Art"))[1][0] == ["Day", "Morning", "Morning"]
    merged = '<tr><td rowspan="2">EEE</td><td>BSc</td></tr>' + row("MSc") + row("CSE", "BSc")
    assert table(merged)[1] == [["EEE", "BSc"], ["EEE", "MSc"], ["CSE", "BSc"]]


def test_a_short_row_does_not_move_a_merged_cell():
    html = (row("Name", "Post", "Room") + '<tr><td>A</td><td>P</td><td rowspan="2">101</td></tr>'
            + row("B") + row("C", "L", "303"))
    assert table(html)[1][2:] == [["B", "", "101"], ["C", "L", "303"]]


def test_a_long_heading_does_not_take_the_others_with_it():
    text = "# " + "alpha " * 350 + "\n\n## Fees\n\n" + rows_to_markdown(FEES)
    chunks = chunk_document(document(text))
    assert sum(c.text.count("alpha") for c in chunks) == 350
    assert all("Fees\n| Programme |" in c.text for c in chunks if "| Programme 1" in c.text)


def test_headings_beside_the_rows_are_not_column_names():
    html = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in ["ab", "cd", "ef"])
    assert table(html)[1] == [["a", "b"], ["c", "d"], ["e", "f"]]


def test_titles_go_above_and_section_names_stay_once():
    html = (
        "<caption>Fees 2026</caption>"
        + '<tr><td colspan="2">All programmes</td></tr>' + row("Dept", "Fee")
        + '<tr><td colspan="2">Evening</td></tr>' + row("CSE", "10")
    )
    titles, rows = table(html)
    assert titles == ["Fees 2026", "All programmes"]
    assert rows == [["Dept", "Fee"], ["Evening", ""], ["CSE", "10"]]


@pytest.mark.parametrize("span", ["0", "-3", "abc", "", "99999999"])
def test_a_strange_span_does_no_harm(span):
    _, rows = table(f'<tr><td rowspan="{span}">a</td><td>b</td></tr>' + row("c", "d"))
    assert len(rows) == 2


def test_a_page_keeps_its_text_when_a_table_lays_it_out():
    inner = f"<table>{row('Dept', 'Fee')}{row('CSE', '10')}</table>"
    html = f"<main><table><tr><td><p>Welcome</p>{inner}</td><td>Menu</td></tr></table></main>"
    page = extract(html, "u")

    assert page.text == "Welcome\n| Dept | Fee |\n| --- | --- |\n| CSE | 10 |\nMenu"
    assert page.tables == [[["Dept", "Fee"], ["CSE", "10"]]]


def test_word_tables_are_read_in_place(tmp_path):
    from docx import Document

    doc = Document()
    doc.add_paragraph("Before")
    grid = doc.add_table(rows=3, cols=3)
    grid.cell(0, 0).merge(grid.cell(1, 0)).text = "Programme"
    grid.cell(0, 1).merge(grid.cell(0, 2)).text = "Fees"
    for (r, c), words in {(1, 1): "Theory", (1, 2): "Lab"}.items():
        grid.cell(r, c).text = words
    for c, words in enumerate(("CSE", "10", "20")):
        grid.cell(2, c).text = words
    doc.add_paragraph("After")
    doc.save(tmp_path / "fees.docx")

    parsed = parse_docx(str(tmp_path / "fees.docx"))
    rows = [["Programme", "Fees – Theory", "Fees – Lab"], ["CSE", "10", "20"]]
    assert parsed["tables"] == [rows]
    assert parsed["text"] == f"Before\n{rows_to_markdown(rows)}\nAfter"


def test_a_docling_table_gives_the_same_rows():
    def cell(text, r, c, heading=False):
        return {
            "text": text, "start_row_offset_idx": r, "start_col_offset_idx": c,
            "column_header": heading,
        }

    programme, fees = cell("Programme", 0, 0, True), cell("Fees", 0, 1, True)
    grid = [
        [programme, fees, fees],
        [programme, cell("Theory", 1, 1), cell("Lab", 1, 2)],
        [cell("CSE", 2, 0), cell("10", 2, 1), cell("20\n", 2, 2)],
    ]
    assert flatten(docling_grid({"grid": grid})) == (
        [], [["Programme", "Fees – Theory", "Fees – Lab"], ["CSE", "10", "20"]]
    )
