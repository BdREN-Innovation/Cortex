"""Word handling shared by keyword search and the refusal check."""

from __future__ import annotations

import re
import unicodedata

# \w leaves out Bangla vowel signs, which would cut "ভর্তি" into pieces. A Bangla
# ending on an English code or a number ("CSEতে", "৫টি") is a word of its own. The
# rest of the Bangla block stays out: ৳ is a currency sign.
_WORD = re.compile(r"[\u0980-\u09e3\u09f0\u09f1\u09fc\u09fe]+|(?:(?![\u0980-\u09ff])\w)+")
_BANGLA_LETTER = re.compile(r"[\u0985-\u09b9\u09ce]")
# Bangla typed in English letters: words that settle it, and words that may be
# English or a name, of which it takes two.
_ROMANISED = re.compile(
    r"\b(?:koto|kobe|kokhon|kothay|kothai|kivabe|kibhabe|kemne|koyta|koita|koyti|vorti|bhorti)\b",
    re.I,
)
_MAYBE_ROMANISED = re.compile(
    r"\b(?:lagbe|lage|korbo|korte|hobe|ache|keno|jabe|chai|naki|ki|ke|er)\b"
)
_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_FULL_STOP = "\u09f7"  # ৷ is a numeral to Unicode, but typed for ।
_JOINERS = re.compile("[\u200c\u200d]")  # invisible, and typed or not at random


def unify_digits(text: str) -> str:
    return text.translate(_DIGITS)


def words(text: str) -> list[str]:
    """A text's words in lower case, with Bangla words whole and digits in one script."""
    text = _JOINERS.sub("", unicodedata.normalize("NFC", text or "")).replace(_FULL_STOP, " ")
    return _WORD.findall(unify_digits(text.lower()))


def has_bangla_letters(text: str) -> bool:
    return bool(_BANGLA_LETTER.search(text))


def is_bangla(text: str) -> bool:
    """Bangla in either script."""
    return bool(
        has_bangla_letters(text)
        or _ROMANISED.search(text)
        or len(set(_MAYBE_ROMANISED.findall(text.lower()))) > 1
    )


# Case endings and the like: "হলের", "হলে" and "হল" are one word.
_BANGLA_ENDINGS = tuple("গুলোর গুলো গুলি দের ের টির টি টা তে কে র ে".split())
# "পরীক্ষায়" is "পরীক্ষা" with an ending, but "সময়" is a word that ends so.
_BANGLA_IN = re.compile("(?<=[\u09be-\u09cc])\u09af\u09bc$")


def _bangla_stem(word: str) -> str:
    """Two letters must be left, vowel signs aside: "কোটা" is not "কো" and an ending."""
    while ending := next(
        (
            e
            for e in _BANGLA_ENDINGS
            if word.endswith(e) and len(_BANGLA_LETTER.findall(word[: -len(e)])) > 1
        ),
        None,
    ):
        word = word[: -len(ending)]
    short = _BANGLA_IN.sub("", word)
    return short if len(_BANGLA_LETTER.findall(short)) > 1 else word


def stem(word: str) -> str:
    """Enough to match departments/department and studies/study."""
    if _BANGLA_LETTER.match(word):
        return _bangla_stem(word)
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


# Stemmed, because they are compared with stemmed words: "does" becomes "doe".
_QUESTION_WORDS = frozenset(
    stem(word)
    for word in """a about an and any are as at be by can could did do does for from get give has
    have how i if in is it its list me much many my of on or our please should tell that the
    their there these this to under university was we were what when where which who whom whose
    why will with would you your""".split()
)
# As typed, because without its ending a name can look like one: "আমির" and "আমি".
# "কাদের" asks "whose", but is left out because it is a common name.
_BANGLA_QUESTION_WORDS = frozenset(
    words(
        """আছে আমরা আমাকে আমাদের আমার আমি আর ই এ এই এটা এটি এবং এর ও ওই কখন কত কতটি কবে করতে করব
    করা করে কয় কয়টা কয়টি কাকে কার কারা কি কিভাবে কী কীভাবে কে কেন কেমন কোথায় কোন কোনটি চাই জন্য
    জানতে তা তাদের তার থেকে দিয়ে নাকি পর্যন্ত পারব পারি বলুন যাবে যায় সম্পর্কে সে হতে হবে হয়
    হয়েছে হলো"""
    )
    + words(
        """কোনটা কোনটির কোনগুলো কোনগুলি কতটা কতজন কয়জন কয়টায় আছেন করবো লাগে লাগবে
        টার টায় টিতে য় ম তেই তেও"""  # these after a number or a code: "১০টায়", "২য়"
    )
    + list(_BANGLA_ENDINGS)
)
_IN_BANGLA = {"cuet": "চুয়েট"}


def asked_terms(question: str, university_id: str) -> list[str]:
    """What a question is about, stemmed: not its question words, nor the
    university's own name, which says nothing on its own site."""
    names = [university_id, _IN_BANGLA.get(university_id, "")]
    ignored = {stem(word) for name in names for word in words(name)} | {university_id}
    terms = []
    for word in words(question):
        term = stem(word)
        if word in _BANGLA_QUESTION_WORDS or term in _QUESTION_WORDS or term in ignored:
            continue
        terms.append(term)
    return terms
