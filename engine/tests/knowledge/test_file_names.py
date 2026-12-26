"""A file is cited by what the website calls it, not by its address."""

from __future__ import annotations

import pytest

from engine.knowledge.file_names import Named, best, file_names, name_in_address

URL = "https://uni.test/forms"
FILE = "https://uni.test/files/17_6a41.pdf"
LINK = '<a href="/files/17_6a41.pdf">{}</a>'
OTHER = '<a href="/files/other.pdf">Download</a>'
ICON = LINK.format("<svg></svg>")


@pytest.mark.parametrize(
    "html, name",
    [
        (LINK.format("Study Leave Form"), "Study Leave Form"),
        # The whole card is the link.
        (LINK.format("<b>11</b><h3>Study Leave Form</h3><i>29 Jun 2026</i>"), "Study Leave Form"),
        (f"<table><tr><td>3</td><td>29 Jun 2026</td><td>Leave Form</td><td>{ICON}</td></tr>"
         f"<tr><td>4</td><td>Travel Form</td><td>{OTHER}</td></tr></table>", "Leave Form"),
        (f"<table><tr><td>Syllabus</td><td>BSc in Fisheries</td><td>{ICON}</td></tr></table>",
         "Syllabus – BSc in Fisheries"),
        (f"<div><h3>Seat allocation</h3><p>29 Sept 2026</p>{LINK.format('Download')}</div>"
         f"<div><h3>Another notice</h3>{OTHER}</div>", "Seat allocation"),
        (f"<main><h6>Vol. 9 No. 1 June 2026</h6><h6>The Famine of 1974</h6><h6>Abstract:</h6>"
         f"<p>Long text</p>{LINK.format('View Full Page')}</main>", "The Famine of 1974"),
        (f"<ul><li>১. ভর্তি বিজ্ঞপ্তি {LINK.format('ডাউনলোড')}</li></ul>", "ভর্তি বিজ্ঞপ্তি"),
        (LINK.format("Prospectus"), "Prospectus"),
        (f"<main><h2>Department of Physics</h2>{LINK.format('Prospectus')}</main>",
         "Prospectus – Department of Physics"),
        # A title that is no heading, and a banner that is.
        (f"<main><h1>Notice</h1><h2>Important Links</h2><div><div>Oral exam schedule</div>"
         f"<div>Published: 15 Oct, 2025</div><p>{LINK.format('Download')}</p></div></main>",
         "Oral exam schedule"),
        # Several files in one row.
        (f"<table><tr><td><h3>Fee list</h3>{OTHER}</td><td><h3>Exam routine</h3>"
         f"{LINK.format('Download')}</td></tr></table>", "Exam routine"),
        (f"<table><tr><td>Department of CSE</td><td>{OTHER}</td>"
         f"<td>{LINK.format('Routine')}</td></tr></table>", "Routine – Department of CSE"),
        (f"<table><tr><th>Circular</th><th>Form</th><th>Short Version</th></tr><tr>"
         f"<td>Recruitment - 13</td><td>{OTHER}</td><td>{LINK.format('View')}</td></tr></table>",
         "Short Version – Recruitment - 13"),
        (f"<ul><li>Fee list {OTHER}<br>Exam routine {LINK.format('Download')}</li></ul>",
         "Exam routine"),
    ],
)
def test_the_name_is_found_where_the_page_has_it(html, name):
    page = f"<body><h1>All our files</h1>{html}</body>"
    assert [found for _sure, found in file_names(page, URL)[FILE]] == [name]


def test_a_file_that_nothing_names_has_none():
    html = f"<body><h1>Files</h1><div>{LINK.format('Download')}{OTHER}</div></body>"
    assert not any(file_names(html, URL).values())
    assert name_in_address("https://uni.test/a/Fee%20list.pdf?v=2") == "Fee list.pdf"


def test_a_file_known_only_by_its_type_is_named_too():
    html = '<a href="/file.php?id=12">Exam routine</a>'
    file = "https://uni.test/file.php?id=12"
    assert file_names(html, URL) == {}
    assert file_names(html, URL, {file}) == {file: [(4, "Exam routine")]}


def test_a_link_to_a_page_of_a_file_does_not_name_the_file():
    html = '<a href="/files/17_6a41.pdf#page=254">One paper of many</a>'
    assert not any(file_names(html, URL).values())


def test_the_best_name_does_not_depend_on_the_order():
    def name_of(*found):
        names = {getattr(best(order), "name", None) for order in (found, found[::-1])}
        assert len(names) == 1
        return names.pop()

    row = Named("Notice on hall seats", 2, "https://uni.test/a", True)
    assert name_of(row, Named("Notice on hall…", 4, "https://uni.test/b", True)) == row.name
    assert name_of(row, Named("Seats", 1, "https://uni.test/b", True)) == row.name
    assert name_of(row, Named("Hall seats 2025", 4, "https://uni.test/b", False)) == row.name
    assert name_of(row, Named("Hall seats", 3, "https://uni.test/bb", True)) == "Hall seats"
    assert name_of(row, Named("Hall seats", 2, "https://uni.test/bb", True)) == row.name
    # Rows about different things, such as two papers in one journal.
    assert name_of(row, Named("Famine of 1974", 2, "https://uni.test/bb", True)) is None
    assert name_of() is None
