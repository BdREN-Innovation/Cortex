"""Chunks that fit the embedding model, and table rows that make sense alone."""

from __future__ import annotations

import re
import subprocess
import sys

import pytest
from bs4 import BeautifulSoup

from engine.contracts.documents import CleanDocument, content_hash
from engine.knowledge.pdf import join_pages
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


@pytest.mark.parametrize(
    "cell", ["Doctoral degree. " * 300, "x" * 6000, "শিক্ষা " * 500], ids=["en", "x", "bn"]
)
def test_every_part_of_a_long_cell_says_its_row_and_column(cell):
    rows = [["Post", "Needs", "Age"], ["Professor", cell, "50"], ["Lecturer", "MSc", "30"]]
    chunks = chunk_document(document("## Jobs\n\n" + rows_to_markdown(rows)))

    assert len(chunks) > 2
    assert max(estimate_tokens(c.text) for c in chunks) <= 350
    lines = [line for c in chunks for line in c.text.split("\n") if line and line != "Jobs"]
    assert all(line.startswith(("Post: Professor; ", "Post: Lecturer; ")) for line in lines)
    text = "".join(re.sub(r"Post: Professor; |Needs: |; Age: 50", "", line) for line in lines[:-1])
    assert re.sub(r"\s", "", text) == re.sub(r"\s", "", cell)


def test_a_long_first_cell_is_written_once_and_shortened_after():
    rows = [["About", "Fee"], ["story " * 600, "10"], ["b", "20"]]
    text = "\n".join(c.text for c in chunk_document(document(rows_to_markdown(rows))))
    (fee,) = [line for line in text.split("\n") if "Fee: 10" in line]
    assert fee.startswith("About: story") and "…; " in fee
    assert 600 <= text.count("story") < 800


@pytest.mark.parametrize("dashes", [["---", "x"], ["---", "---"], ["-", "-"]])
def test_dashes_in_a_table_do_not_end_it(dashes):
    rows = [["Name", "Fee"], *([f"P{n}", str(n)] for n in range(300))]
    rows[5] = dashes
    chunks = chunk_document(document(rows_to_markdown(rows)))
    assert all(c.text.startswith("| Name | Fee |\n| ---") for c in chunks)


def test_many_headings_never_push_the_text_out():
    text = "\n\n".join("#" * n + " " + f"level{n} " * 14 for n in range(1, 7))
    chunks = chunk_document(document(text + "\n\n" + rows_to_markdown(FEES)))
    words = " ".join(c.text for c in chunks)
    assert all(f"level{n}" in words for n in range(1, 7))
    assert all("| Programme | Fees" in c.text for c in chunks if "| Programme 1" in c.text)
    assert len(chunks) < 35


def test_a_heading_at_the_end_of_a_page_counts_for_the_text_under_it():
    doc = document("## Fees\n\nIt is 500 taka.", page_offsets=[[0, 1], [9, 2]])
    (chunk,) = chunk_document(doc)
    assert (chunk.meta["page_start"], chunk.meta["page_end"]) == (1, 2)


def test_two_tables_with_no_line_between_stay_apart():
    first = rows_to_markdown([["A", "B"], ["1", "-"]])
    second = rows_to_markdown([["C", "D"], ["3", "4"]])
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
    cohere = {"embedding_provider": "cohere"}
    assert IndexConfig.from_dict(cohere).chunk.tokenizer == "FacebookAI/xlm-roberta-base"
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
    assert sum(c.text.count("alpha") for c in chunks) >= 350
    assert all("Fees\n| Programme |" in c.text for c in chunks if "| Programme 1" in c.text)


def test_a_title_that_was_not_merged_is_still_a_title():
    html = row("Teachers") + row("Name", "Room", "Dept") + row("A", "101", "EEE")
    assert table(html) == (["Teachers"], [["Name", "Room", "Dept"], ["A", "101", "EEE"]])
    # Two columns cannot tell a title from a heading beside an empty one.
    assert table(row("Name", "") + row("A", "1") + row("B", "2"))[0] == []


def test_a_heading_beside_its_value_becomes_a_line():
    html = "".join(f"<tr><th>{k}:</th><td>{v}</td></tr>" for k, v in ["ab", "cd", "ef"])
    page = extract(f"<main><table>{html}</table></main>", "u")
    assert (page.text, page.tables) == ("a: b\nc: d\ne: f", [])


@pytest.mark.parametrize("tag", ["th", "td"])
def test_an_empty_remark_does_not_make_a_heading_of_the_first_row(tag):
    html = f'<tr><{tag} colspan="2">Member</{tag}><{tag}>Remarks</{tag}></tr>'
    html += row("1", "Dr A", "") + row("2", "Dr B", "Chair")
    assert table(html)[1][:2] == [["Member", "Member", "Remarks"], ["1", "Dr A", ""]]


@pytest.mark.parametrize("tag", ["th", "td"])
def test_names_under_a_merged_heading_are_joined_whatever_the_markup(tag):
    top = f'<tr><{tag}>Prog</{tag}><{tag} colspan="2">Fees</{tag}></tr>'
    data = row("BSc", "100", "900")
    for below, names in (
        (("Lab", "Total"), ["Fees – Lab", "Fees – Total"]),
        (("1st Term", "2025"), ["Fees – 1st Term", "Fees – 2025"]),
        (("100", "900"), ["Fees", "Fees"]),
    ):
        assert table(top + row("", *below) + data)[1][0] == ["Prog", *names]


def test_numbers_and_signs_can_name_columns():
    top = '<tr><td rowspan="2">Dept</td><td colspan="2">Seats</td></tr>'
    for below in (("2022-23", "২০২৩-২৪"), ("Number", "%"), ("1", "2")):
        names = table(top + row(*below) + row("CSE", "130", "120"))[1][0]
        assert names == ["Dept", *(f"Seats – {name}" for name in below)]


def test_values_under_headings_that_are_all_merged_stay_values():
    top = '<tr><th colspan="2">From campus</th><th colspan="2">From city</th></tr>'
    buses = [["7:00 AM", "Gate", "8:00 AM", "Market"], ["1:00 PM", "Gate", "2:00 PM", "Market"]]
    assert table(top + "".join(row(*bus) for bus in buses))[1][1:] == buses


def test_facts_keep_their_caption_and_title():
    html = "<caption>Registrar</caption><tr><th colspan=2>Office</th></tr>"
    html += "<tr><th>Phone</th><td>123</td></tr>"
    page = extract(f"<main><table>{html}</table></main>", "u")
    assert page.text == "Registrar\nOffice\nPhone: 123"


def test_names_with_numbers_stay_on_long_rows():
    names = ["Criterion", "Good (60 to 79 marks)", "Poor (0 to 59 marks)"]
    cells = ["The work is clear. " * 40, "It has 2 gaps. " * 40]
    rows = [names, ["Design", *cells], ["Report", *cells]]
    chunks = chunk_document(document(rows_to_markdown(rows)))
    for line in "\n".join(c.text for c in chunks).split("\n"):
        assert not line or line.startswith(("Criterion: Design; ", "Criterion: Report; "))
        assert not line or "Good (60" in line or "Poor (0" in line


def test_headings_count_when_a_row_is_measured():
    heads = "\n\n".join("#" * n + " " + f"level{n} " * 8 for n in (1, 2, 3))
    for size in range(150, 340, 10):
        rows = [["Course", "Topics"], *([c, "word " * size] for c in ("CSE-A", "CSE-B"))]
        chunks = chunk_document(document(f"{heads}\n\n{rows_to_markdown(rows)}"))
        assert all("CSE-" in c.text for c in chunks if "word" in c.text)


def test_a_title_above_an_empty_corner_is_a_title():
    titles, rows = table(row("Fees", "", "") + row("", "Lab", "Total") + row("BSc", "1", "2"))
    assert (titles, rows[0]) == (["Fees"], ["", "Lab", "Total"])


def test_a_long_table_without_headings_does_not_pair_its_rows():
    terms = [
        [f"Year {y} Term {t}", *(f"PHY {y}{t}{n} Optics and Waves 3 Credits" for n in range(40))]
        for y in range(1, 4)
        for t in (1, 2)
    ]
    text = "\n".join(c.text for c in chunk_document(document(rows_to_markdown(terms))))
    for line in text.split("\n"):
        assert len(set(re.findall(r"Year \d Term \d", line))) <= 1
    assert all(cell in text for term in terms for cell in term)


def test_a_long_heading_closes_the_one_before():
    long = "Rules for the admission of candidates from other universities " * 12
    rooms, credits = "Rooms are shared. " * 40, "Credits move. " * 200
    text = f"## Hostel rules\n\n{rooms}\n\n## {long}\n\n{credits}"
    chunks = chunk_document(document(text))
    moved = [c.text for c in chunks if "Credits move" in c.text]
    assert moved and all(t.startswith("Rules for the admission") for t in moved)
    assert " ".join(long.split()) in " ".join(" ".join(c.text for c in chunks).split())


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


def test_word_cells_keep_inner_tables_and_repeated_words(tmp_path):
    from docx import Document

    doc = Document()
    grid = doc.add_table(rows=2, cols=2)
    for cell, words in zip((c for r in grid.rows for c in r.cells), ("Prog", "Fees", "BSc", "See")):
        cell.text = words
    inner = grid.cell(1, 1).add_table(rows=1, cols=2)
    inner.cell(0, 0).text, inner.cell(0, 1).text = "Lab", "500"
    doc.add_paragraph("Signed")
    names = doc.add_table(rows=4, cols=1)
    for n, words in enumerate(("Dr A", "Professor", "Dr B", "Professor")):
        names.cell(n, 0).text = words
    doc.save(tmp_path / "a.docx")

    text = parse_docx(str(tmp_path / "a.docx"))["text"]
    assert "| BSc | See Lab 500 |" in text
    assert text.endswith("Signed\nDr A\nProfessor\nDr B\nProfessor")


def test_word_content_controls_are_read(tmp_path):
    from docx import Document
    from docx.oxml import OxmlElement

    def wrap(element):
        control, content = OxmlElement("w:sdt"), OxmlElement("w:sdtContent")
        element.addprevious(control)
        control.append(content)
        content.append(element)

    doc = Document()
    grid = doc.add_table(rows=3, cols=3)
    words = iter("Day Time Room Sun 9 A Mon 10 B".split())
    for cell in [c for r in grid.rows for c in r.cells]:
        cell.text = next(words)
    wrap(grid.cell(1, 1)._tc)
    wrap(grid.rows[2]._tr)
    wrap(grid._tbl)
    doc.save(tmp_path / "a.docx")
    rows = [["Day", "Time", "Room"], ["Sun", "9", "A"], ["Mon", "10", "B"]]
    assert parse_docx(str(tmp_path / "a.docx"))["tables"] == [rows]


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


@pytest.mark.parametrize("title, heading, expected", [
    ("The University", "Civil Engineering", "Civil Engineering | The University"),
    ("Civil Engineering - The University", "civil  engineering", None),
    ("The University", "", None),
    ("The University", "word " * 40, None),
    ("", "Civil Engineering", "Civil Engineering"),
])
def test_a_title_says_what_the_page_is_about(title, heading, expected):
    html = f"<title>{title}</title><h1> </h1><h1>{heading}</h1><main>Text</main>"
    assert extract(html, "u").title == (title if expected is None else expected)


def pages_of(rows: list[list[str]], size: int) -> str:
    """A list as Docling reads it from a PDF: a table a page, names on the first."""
    parts = [rows[n : n + size] for n in range(0, len(rows), size)]
    return "\n\n".join(rows_to_markdown(part) for part in parts)


@pytest.mark.parametrize("digits", ["0123456789", "০১২৩৪৫৬৭৮৯"])
def test_a_list_that_goes_on_over_the_page_keeps_its_names(digits):
    people = [
        [str(n).translate(str.maketrans("0123456789", digits)), f"Person{n}x", "Civil Engineering"]
        for n in range(1, 160)
    ]
    chunks = chunk_document(document(pages_of([["No", "Name", "Dept"], *people], 40)))
    assert len(chunks) > 5
    assert all("| No | Name | Dept |" in c.text for c in chunks)
    text = "\n".join(c.text for c in chunks)
    assert all(text.count(f"Person{n}x") == 1 for n in range(1, 160))


def test_a_list_without_names_does_not_take_a_person_for_them():
    people = [[str(n), f"Person{n}x", "Civil Engineering " * 3] for n in range(51, 150)]
    text = "\n".join(c.text for c in chunk_document(document(rows_to_markdown(people))))
    assert all(text.count(f"Person{n}x") == 1 for n in range(51, 150))
    long = [["51", "Rahim", "graphs"], ["52", "Karim", "words " * 500]]
    lines = "\n".join(c.text for c in chunk_document(document(rows_to_markdown(long)))).split("\n")
    assert not [line for line in lines if "Rahim" in line and "Karim" in line]
    assert all(line.startswith("52; Karim; ") for line in lines if "words" in line)


def test_a_title_in_the_first_row_does_not_replace_the_names():
    rows = [["Seat plan 2026", "", ""], ["Roll", "Name", "Room"]]
    rows += [[f"A{n}", f"Person{n}", "101"] for n in range(150)]
    chunks = chunk_document(document(rows_to_markdown(rows)))
    assert all("| Roll | Name | Room |\n| ---" in c.text for c in chunks if "Person" in c.text)
    assert sum(c.text.count("Seat plan 2026") for c in chunks) == 1


def test_a_cell_beyond_the_last_name_is_kept():
    table = f"| A | B |\n| --- | --- |\n| x | {'words ' * 400}| Extra |\n| y | z |"
    assert "Extra" in "".join(c.text for c in chunk_document(document(table)))


def test_asking_does_not_wait_for_the_chunker():
    code = """
import sys, engine.knowledge.rag, engine.knowledge.retriever, engine.knowledge.graph_boost
assert not {"docling_core", "transformers"} & set(sys.modules)
from engine.knowledge import ChunkConfig, chunk_documents
assert ChunkConfig().target_tokens == 350
"""
    subprocess.run([sys.executable, "-c", code], check=True)


def test_pages_are_named_in_a_file_without_blank_lines():
    """Then the whole file is one block. The line repeated on each page must not mislead."""
    text, offsets = "", []
    for number in range(1, 7):
        offsets.append([len(text), number])
        text += "Rajshahi University\n" + f"word{number} on this page goes on.\n" * 30
    chunks = chunk_document(document(text, page_offsets=offsets), ChunkConfig(100))

    assert len(chunks) > 6
    for chunk in chunks:
        inside = {int(n) for n in re.findall(r"word(\d)", chunk.text)}
        # It may end with the first line of the next page.
        last = max(inside) + chunk.text.endswith("University")
        assert (chunk.meta["page_start"], chunk.meta["page_end"]) == (min(inside), last)


def _words(page, count):
    return " ".join([f"word{page}"] * count)


@pytest.mark.parametrize(
    "pages",
    [
        # A line too long for one chunk, whose end is joined to what follows it.
        [f"{_words(n, 20)}\n{_words(n, 400)}\nsigned word{n}" for n in range(1, 5)],
        # A short line that goes with the block before, then a long one.
        [f"{_words(1, 30)}\n\nNotes word1\n{_words(1, 400)}"]
        + [_words(n, 200) for n in range(2, 6)],
        # The same with a table before it, which is written in another way.
        [f"{_words(n, 9)}\n\n| Fee | word{n} |\n| --- | --- |\n| a | {n} |\n\nword{n}\n"
         + _words(n, 300) for n in range(1, 5)],
        *([f"{_words(1, a)}\n{_words(1, 10)}", f"word2 end\n\n{_words(2, 40)}"]
          for a in range(60, 125, 5)),
    ],
)
def test_a_chunk_of_one_page_never_names_another(pages):
    text, offsets = join_pages(pages)
    for size in (100, 350):
        for chunk in chunk_document(document(text, page_offsets=offsets), ChunkConfig(size)):
            inside = {int(n) for n in re.findall(r"word(\d)", chunk.text)}
            named = (chunk.meta["page_start"], chunk.meta["page_end"])
            assert named == (min(inside), max(inside))
