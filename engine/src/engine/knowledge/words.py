"""English word handling shared by keyword search and the refusal check."""

from __future__ import annotations


def stem(word: str) -> str:
    """Enough to match departments/department and studies/study."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


# Stemmed, because they are compared with stemmed words: "does" becomes "doe".
QUESTION_WORDS = frozenset(
    stem(word)
    for word in """a about an and any are as at be by can could did do does for from get give has have how i
    if in is it its list me much many my of on or our please should tell that the their there
    these this to under university was we were what when where which who whom whose why will
    with would you your""".split()
)
