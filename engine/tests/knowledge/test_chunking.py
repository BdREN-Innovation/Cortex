"""Chunks that fit the embedding model, and table rows that make sense alone."""

from __future__ import annotations

import re
import subprocess
import sys

import pytest

from engine.contracts.documents import CleanDocument, content_hash
from engine.knowledge.chunking import ChunkConfig, chunk_document, estimate_tokens
from engine.knowledge.extraction import rows_to_markdown
from engine.knowledge.indexer import IndexConfig


def document(text: str, **meta) -> CleanDocument:
    return CleanDocument(
        doc_id="d", source_url="u", canonical_url="u", title="t", text=text,
        content_hash=content_hash(text), fetched_at="", meta=meta,
    )


FEES = [["Programme", "Fees – Theory", "Fees – Lab"]] + [
    [f"Programme {n}", str(1000 + n), str(5000 + n)] for n in range(150)
]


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


def test_a_long_heading_does_not_take_the_others_with_it():
    text = "# " + "alpha " * 350 + "\n\n## Fees\n\n" + rows_to_markdown(FEES)
    chunks = chunk_document(document(text))
    assert sum(c.text.count("alpha") for c in chunks) >= 350
    assert all("Fees\n| Programme |" in c.text for c in chunks if "| Programme 1" in c.text)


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
