"""What a file is and which department it concerns, read from its title by rule.

The same rules read a question, so "when is the EEE exam?" and "EEE 22 Batch
final examination routine" arrive at the same two labels. No model is involved.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from engine.knowledge.words import unify_digits

# Read in order; the first that fits wins, so the narrow ones come first.
_BY_TITLE = [
    (type, re.compile(unicodedata.normalize("NFC", pattern), re.I))
    for type, pattern in (
        (
            "tender",
            r"\btenders?\b|\be-?gp\b|quotation|\bauction\b|expression of interest|দরপত্র"
            r"|^(?!.*\b(?:training|workshop|seminar)\b).*\bprocurement\b",
        ),
        ("scholarship", r"scholarship|stipend|fellowship|financial aid|বৃত্তি"),
        ("exam", r"\bexam\w*\b.*\bform fill"),
        ("form", r"\bforms?\b|\bformat\b|cover letter|^application for\b|ফরম"),
        (
            "admission_list",
            r"\b(?:eligible|aligable|selected|selection|waiting|merit)\b.*"
            r"(?:admission|diploma|\bpg\W+dip)|\bresults?\b.*\badmission"
            r"|\badmission\b.*\b(?:list|results?|eligible|selected)\b"
            r"|\bstudents? admitted to\b.*\blevel for\b|\bstudent ids? (?:list|allocation)\b",
        ),
        ("admission", r"admission|prospectus|ভর্তি"),
        (
            "calendar",
            r"academic calend[ae]r|holiday|\bterm vacation|ছুটির তালিকা"
            r"|\b(?:postponement|suspension)\W+(?:of\W+)?(?:the\W+)?(?:all\W+)?class"
            r"|(?:cancellation|suspension) of (?:all )?academic",
        ),
        (
            "job",
            r"recruitment|walk-?in|\bvacanc|\bappointment noti|job circular|নিয়োগ বিজ্ঞপ্তি",
        ),
        ("course", r"course registration"),
        ("result", r"\bresults?\b|ফলাফল"),
        (
            "exam",
            r"\bexam(?:s|ination|inations)?\b|self[- ]study|\bviva\b|\bquiz"
            r"|\bclass tests?\b|পরীক্ষা",
        ),
        ("class_routine", r"class (?:routine|schedule)|class[- ]?time|ক্লাস রুটিন"),
        ("thesis", r"\bthesis\b|\bsupervisors?\b|dissertation|\bproposal presentation"),
        (
            "opportunity",
            r"call for|course ?work opportunit|\btraining\b|workshop|\bsemin[ae]r\b|conference",
        ),
        (
            "event",
            r"orientation|celebrat|competition|contest|tournament|\bsports?\b|ceremony"
            r"|final match|\bfixture\b|festival|\b(?:book|job|science) fair\b"
            r"|\bin memory of\b|\bday\b.*\bprogram"
            r"|\b(?:mourning|university|language) day\b",
        ),
        # \\b would split at Bangla vowel signs, and "অফিস" (office) contains "ফি" (fee).
        ("fee", r"\bfees?\b|(?<![\u0980-\u09ff])ফি(?![\u0980-\u09ff])"),
        (
            "course",
            r"course (?:distribution|list)|registration notice|offered courses?"
            r"|subject list|curriculum|bulletin|syllabus",
        ),
        ("order", r"\b(?:leave|office) orders?\b|অফিস আদেশ"),
        (
            "rule",
            r"\brules?\b|regulation|ordinance|\bprinciples\b|qualification|নীতিমালা",
        ),
        ("manual", r"\bmanual\b|guidelines?\b|how to\b"),
        ("report", r"(?<!\bi )(?<!\bto )\breports?\b"),
    )
]
TYPES = sorted({type for type, _ in _BY_TITLE})

# Other ways a question asks for a type, beside the words its titles use.
_ALSO_ASKED = {
    type: re.compile(pattern, re.I)
    for type, pattern in {
        "admission": r"\badmi(?:ssion|t\b|tted)|\benrol"
        r"|\bapply\b.*(?:program|(?<!a )degree|course)",
        "calendar": r"holiday|calendar",
        "class_routine": r"class (?:routine|schedule)|timetable",
        "course": r"curriculum|syllabus|\bcredits?\b(?! card)|\bcourses?\b",
        "exam": r"\bexam",
        "job": r"\bjobs?\b|interview|vacanc|research (?:assistant|associate)|\bpost of\b"
        r"|recruit|salary|\bhiring\b",
        "order": r"\b(?:casual|duty|earn(?:ed)?|maternity|sick|study)\W+leave\b"
        r"|\bleave (?:of|order)",
        "rule": r"\brules?\b|regulation|\ballowed\b|qualification",
        "tender": r"\bbid(?:s|der|ders|ding)?\b|supplier|contractor",
    }.items()
}
# A session is both of its years: a notice for 2025-26 may be posted in either.
_YEAR = re.compile(r"(?<!\d)(20[12]\d)(?:\s*[-–/]\s*(?:20)?([12]\d))?(?!\d)")


# What a department is called beside its name and its code, by the words of its
# name. Shared by every university: a name no graph holds is never looked for.
_ALSO_CALLED = {
    ("architecture",): r"(?<!\w)ARCH\b",
    ("biomedical", "engineering"): r"(?<!\w)(?i:bio\W?medical)\b",
    ("chemistry",): r"(?<!\w)(?i:chem)\b",
    ("computer", "science", "engineering"): r"(?<!\w)(?i:computer science)\b",
    ("disaster", "engineering", "management"): r"(?<!\w)(?:DME|(?i:disaster management))\b",
    ("electrical", "electronic", "engineering"): (
        r"(?<!\w)(?i:electrical\W+(?:dep(?:t|artment)|engineering))\b"
    ),
    ("mathematics",): r"(?<!\w)(?i:maths?)\b",
    ("institute", "information", "communication", "technology"): (
        r"(?<!\w)(?i:PG\W+Dip\w*|Diploma)\W+(?:in\W+)?ICT\b"
    ),
}
# Ordinary words too ("civil works"), so only where a department is being named:
# "Dept. of Civil", "Assistant-Civil", "(Mechanical)", "Arch 21 Batch".
_SHORT = {
    ("architecture",): "arch",
    ("civil", "engineering"): "civil",
    ("mechanical", "engineering"): "mechanical",
    ("nuclear", "engineering"): "nuclear",
    ("petroleum", "mining", "engineering"): "petroleum",
}
_NAMED_BEFORE = r"(?:\bdep(?:t|artment)\W+(?:of\W+)?|\bbatch\W+|-\s*|\()"
_NAMED_AFTER = r"(?=\W+(?:\d\d\W+batch|batch|dep(?:t|artment)|engineering|L-\d|level)\b)"


def _plain(title: str) -> str:
    """A title as the rules read it. Never quoted: a quote stays as the page has it."""
    return unicodedata.normalize("NFC", title).replace("_", " ")


def _key(name: str) -> tuple[str, ...]:
    """A name as its bare words, so "&" and "and" are one spelling."""
    words = re.findall(r"\w+", name.lower())
    return tuple(w for w in words if w not in ("and", "of", "the", "department", "dept"))


def type_of_title(title: str) -> str:
    """One word of TYPES, or nothing when no rule fits."""
    title = _plain(title)
    return next((type for type, pattern in _BY_TITLE if pattern.search(title)), "")


def types_asked(question: str) -> set[str]:
    """Every type a question could be about: unlike a title, it may fit several."""
    question = _plain(question)
    rules = [*_BY_TITLE, *_ALSO_ASKED.items()]
    asked = {type for type, pattern in rules if pattern.search(question)}
    if asked & {"admission", "admission_list"}:
        asked |= {"admission", "admission_list"}
    return asked


def years_in(text: str) -> set[str]:
    years = set()
    for first, second in _YEAR.findall(unify_digits(text)):
        years.add(first)
        if second and int(first[2:]) + 1 == int(second):
            years.add("20" + second)
    return years


class Units:
    """A university's departments and institutes, found by name in a title or question."""

    def __init__(self, units: Iterable[tuple[str, str, str]], *, typed: bool = False) -> None:
        """`units` are (id, name, code). `typed` is for text a person typed, where
        "cse" means CSE; a title is trusted to use capitals."""
        self.by_name: dict[tuple[str, ...], str] = {}
        self.patterns: dict[str, re.Pattern] = {}
        for id, name, code in units:
            words = _key(name)
            self.by_name[words] = id
            spelled = r"\W+(?:(?:and|of|the)\W+)*".join(rf"{word}s?" for word in words)
            # "Computer Architecture" is a subject, not the department.
            ways = [rf"(?<!\w)(?i:(?<!computer ){spelled})\b"]
            if code.isupper() or (code and len(code) <= 5):
                code = re.escape(code.upper())
                ways.append(
                    rf"(?<!\w){f'(?i:{code})' if typed and len(code) > 2 else code}(?![A-Za-z0-9])"
                )
            if words in _ALSO_CALLED:
                ways.append(_ALSO_CALLED[words])
            if short := _SHORT.get(words):
                ways.append(
                    rf"(?i:{_NAMED_BEFORE}{short}\b(?!\W+works?\b)|(?<!\w){short}\b{_NAMED_AFTER})"
                )
            self.patterns[id] = re.compile("|".join(ways))

    def named(self, name: str) -> str | None:
        return self.by_name.get(_key(name))

    def named_in(self, title: str) -> list[str]:
        """Each one the text names. The longest name claims its words first, so
        "Biomedical Engineering" is never read as something shorter inside it."""
        title = _plain(title)
        if title.isupper():
            title = re.sub(r"\bME\b", "me", title)  # here it is the pronoun
        found = [(id, m) for id, pattern in self.patterns.items() for m in pattern.finditer(title)]
        found.sort(key=lambda pair: (-len(pair[1][0]), pair[1].start()))
        taken: list[tuple[int, int]] = []
        ids = set()
        for id, m in found:
            if all(m.end() <= start or m.start() >= end for start, end in taken):
                taken.append(m.span())
                ids.add(id)
        return sorted(ids)
