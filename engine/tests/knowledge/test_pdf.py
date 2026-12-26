"""Telling a PDF's broken text from real text."""

from engine.knowledge.pdf import lacks_common_words


def test_a_few_common_words_by_chance_do_not_make_garbled_text_readable():
    garbled = "ftt qOag fu rycrent qcnt ml rsT qfeT itrT gq pls " * 20
    assert lacks_common_words(garbled)
    assert lacks_common_words(garbled + "a to")
    assert not lacks_common_words("Result Submission Exam Controller Last Date Year " * 7 + "of")
    assert not lacks_common_words("The last date for submission of the form is Monday. " * 5)
