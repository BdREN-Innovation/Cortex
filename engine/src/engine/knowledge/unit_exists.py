"""Does the university have a law department? The graph decides, not a document.

A university's site lists its departments, institutes and faculties in full, so
a subject that is not listed is a "no". Left to the documents, "Law/Estate
Branch" in a routine became a law department. Offices are different: no page
lists them all, so one may be confirmed but is never denied.

A wrong "no" is worse than none, so it takes more than failing to find a name:

    a listed name, code or short form     "Yes", with the page
    a unit of another kind, or an office  what it is instead
    close to listed names, or misspelt    the closest names, without a verdict
    a subject that is not listed (law)    "No", with the whole list
    anything else ("strong CSE", "18")    None: the question goes to the documents
"""

from __future__ import annotations

import re
import time
import unicodedata
from datetime import date
from difflib import SequenceMatcher

from engine.contracts.answers import Answer
from engine.knowledge.file_labels import Units
from engine.knowledge.graph_answers import GraphAnswers, _words, _Writer

_KINDS = {
    "department": "department",
    "dept": "department",
    "institute": "institute",
    "faculty": "faculty",
    "faculties": "faculty",
    **dict.fromkeys(("office", "section", "branch", "center", "centre"), "office"),
}
_KIND = (
    r"(?P<kind>departments?|dept|institutes?|faculty|faculties"
    r"|office|section|branch|cent(?:er|re))"
)
_OURS = r"(?:UNIVERSITY|(?:the|this|your|our) university|you|we)"
_WHAT = (
    rf"(?:(?:(?P<article>an?|the|any|some)\s)?(?P<before>\S.*?)\s{_KIND}"
    rf"|(?:(?:an?|the|any)\s)?{_KIND.replace('kind', 'kind2')}"
    r"\s(?P<link>of|for|called|named)\s(?P<after>\S.*?))"
)
_PLACE = rf"(?:\s(?:in|at|of|within|under)\s{_OURS})?"
_END = r"(?:\s(?:now|currently|right now|at present|yet|or not|today))*"
_ASKED = [
    re.compile(
        rf"(?:(?:please|so|and|also|hello|hi)\s)*"
        rf"(?:(?:(?:can|could) you )?(?:please )?tell me (?:if|whether)\s"
        rf"|(?:i (?:want|would like) to know|do you know) (?:if|whether)\s)?"
        rf"(?:(?:in|at)\s{_OURS}\s)?{form}",
        re.I,
    )
    for form in (
        rf"(?:(?:is|are) there|there (?:is|are)){_PLACE}\s{_WHAT}(?:\savailable)?{_PLACE}{_END}",
        rf"(?:(?:does|do)\s)?{_OURS}\s(?:(?:also|currently|even|actually)\s)?"
        rf"(?:have|has|offer|run)\s{_WHAT}{_PLACE}{_END}",
        rf"(?:has|have)\s{_OURS}\s(?:got\s)?{_WHAT}{_END}",
        # Not "available today": that asks whether it is open.
        rf"is\s{_WHAT}\s(?P<available>available){_PLACE}",
        # "Is Law a department of CUET?"
        rf"is\s(?:the\s)?(?P<before>\S.*?)\san?\s(?:academic\s)?{_KIND}{_PLACE}{_END}",
    )
]


def _any_of(words: str) -> re.Pattern:
    """Bangla words anywhere, because endings follow them; English letters as words."""
    found = unicodedata.normalize("NFC", words).split()
    latin = "|".join(w for w in found if w.isascii())
    return re.compile(rf"{'|'.join(w for w in found if not w.isascii())}|\b(?:{latin})\b", re.I)


_TYPED_OFFICE = _any_of(
    "শাখা দপ্তর দফতর অফিস সেকশন কার্যালয় কেন্দ্র সেন্টার shakha sakha doptor office section branch cell"
)
_TYPED_UNIT = _any_of(
    "বিভাগ ডিপার্টমেন্ট অনুষদ ফ্যাকাল্টি ইনস্টিটিউট ইন্সটিটিউট department dept institute faculty bivag bibhag"
)
_DROPPED = re.compile(r"^(?:(?:an?|the|any|its|own|both|either)\s+)+", re.I)
_SPELLINGS = {
    **dict.fromkeys(("eng", "engg", "engr", "engineer"), "engineering"),
    **{"sci": "science", "tech": "technology", "comp": "computer", "harbour": "harbor"},
    **{"developement": "development", "centre": "center"},
}
_SMALL = set("and of the for department departments dept institute faculty school".split())
# True of many units, so alone they name none, and sharing one means little.
_GENERIC = set(
    """engineering science sciences technology technologies management research studies study
    applied general information academic""".split()
)
_NO_OFFICE = {"student", "students", "control"}  # "a student branch" is not the welfare office
_OFFICE_WORDS = {"office", "section", "branch", "center", "directorate"}
# Subjects that universities have departments of. Only these can be a "no".
_SUBJECTS = set(
    """law legal llb pharmacy pharmaceutical pharmaceutics pharmacology medicine medical mbbs dental
    dentistry nursing surgery anatomy physiology psychology psychiatry public health nutrition food
    agriculture agricultural agronomy veterinary fisheries forestry horticulture soil botany zoology
    biology biological microbiology biochemistry biotechnology genetics genetic ecology geography
    geology geological geophysics oceanography marine maritime naval textile textiles leather
    garments fashion chemical ceramic ceramics glass polymer production automobile automotive
    aerospace aeronautical aviation space software data cyber robotics artificial intelligence
    machine learning statistics statistical economics finance financial accounting accountancy
    banking insurance marketing business commerce bba mba administration tourism hospitality hotel
    sociology social anthropology political politics international relations history archaeology
    philosophy theology islamic religion religious arabic bangla bengali english french chinese
    japanese german language languages linguistics literature journalism media film music fine arts
    art drama theatre dance design graphic interior landscape sports physical education criminology
    military defence peace conflict women gender demography population nanotechnology nanoscience
    optics astronomy astrophysics actuarial logistics supply chain instrumentation railway transport
    transportation structural geotechnical hydrology irrigation renewable power library""".split()
)

_SAY = {
    False: {
        "yes": "Yes. {uni}'s website lists {name} as {a} {kind} {mark}.",
        "other": "{name} is {a} {found} at {uni}, not one of the {count} {kinds} its website "
        "lists {mark}.",
        "no": "No. {uni}'s website lists {count} {kinds}, and {asked} is not one of them.",
        "list": "The {count} {kinds}:",
        "closest": "{uni}'s website lists no {kind} called exactly “{asked}”. "
        "The closest: {names}.",
        "similar": "Similar names: {names}.",
        "offices": "This is the list of academic {kinds}; an office may still use that name.",
    },
    True: {
        "yes": "হ্যাঁ। {uni}-এর ওয়েবসাইটে {name} একটি {kind} হিসেবে তালিকাভুক্ত {mark}।",
        "other": "{name} {uni}-এর একটি {found}, ওয়েবসাইটে তালিকাভুক্ত {count}টি {kinds}ের "
        "একটি নয় {mark}।",
        "no": "না। {uni}-এর ওয়েবসাইটে {count}টি {kinds}ের তালিকা আছে, {asked} তার মধ্যে নেই।",
        "list": "{count}টি {kinds}:",
        "closest": "{uni}-এর ওয়েবসাইটে ঠিক “{asked}” নামে কোনো {kind} তালিকাভুক্ত নেই। "
        "কাছাকাছি নাম: {names}।",
        "similar": "কাছাকাছি নাম: {names}।",
        "offices": "এটি একাডেমিক {kinds}ের তালিকা; কোনো অফিসের এমন নাম থাকতে পারে।",
        "read": "ওয়েবসাইটটি {day} {month} {year} তারিখে পড়া হয়েছে।",
    },
}
_NAMES = {
    False: {
        "department": ("department", "departments"),
        "institute": ("institute", "institutes"),
        "faculty": ("faculty", "faculties"),
        "office": ("office", "offices"),
    },
    True: {
        "department": ("বিভাগ", "বিভাগ"),
        "institute": ("ইনস্টিটিউট", "ইনস্টিটিউট"),
        "faculty": ("অনুষদ", "অনুষদ"),
        "office": ("অফিস", "অফিস"),
    },
}


def unit_exists(
    graph: GraphAnswers, question: str, *, asked_as: str = "", bangla: bool = False
) -> Answer | None:
    """The answer to `question`, which is in English. `asked_as` is the question as
    the person typed it, and `bangla` the language to answer in."""
    started = time.monotonic()
    read = _read(graph, question)
    if read is None:
        return None
    kind, word, name, teachers = read
    typed = unicodedata.normalize("NFC", asked_as)
    if _TYPED_OFFICE.search(typed) and not _TYPED_UNIT.search(typed):
        kind = "office"  # whatever the translation made of "শাখা"
    finder = _Finder(graph)
    say = _Sayer(graph, bangla)
    if kind == "office":
        if not (found := finder.office(name, center=word == "center")):
            return None
        say("yes", "office", found)
        return say.answer(asked_as or question, started)
    if not finder.of_kind[kind]:
        return None  # a graph that lists none knows nothing about them

    results = [(name, *finder.settle(name, kind))]
    if results[0][1] != "yes":
        parts = [p for p in re.split(r"\s*(?:,|/|&|\band\b|\bor\b)\s*", name) if p]
        each = [(part, *finder.settle(part, kind)) for part in parts]
        if (
            len(each) > 1
            and all(verdict in ("yes", "other", "no") for _, verdict, _ in each)
            and (re.search(r",|/|\bor\b", name) or any(v == "yes" for _, v, _ in each))
        ):
            results = each

    count, missing = len(finder.of_kind[kind]), False
    for asked, verdict, units in results:
        if verdict == "unknown" or (verdict == "other" and kind == "faculty"):
            return None
        if verdict != "yes" and teachers and "অনুষদ" not in typed:
            return None  # "a statistics faculty" is more likely a teacher
        asked = asked[0].upper() + asked[1:]
        if verdict in ("yes", "other"):
            say(verdict, kind, units[0], count=count)
            continue
        say(verdict, kind, count=count, asked=asked, names=say.names(units))
        if verdict == "no":
            missing = True
            if units:
                say("similar", kind, names=say.names(units))
    if missing:
        if kind == "department":
            say("offices", kind)
        say("list", kind, count=count)
        for unit in sorted(finder.of_kind[kind], key=graph.name.get):
            say.item(unit)
    return say.answer(asked_as or question, started)


def _read(graph: GraphAnswers, question: str) -> tuple[str, str, str, bool] | None:
    """The kind of unit asked about, the word used for it, the name given, and
    whether it may be teachers that are meant."""
    text = re.sub(r"\b(?:[A-Za-z]\.){2,}", lambda m: m[0].replace(".", ""), question)  # E.E.E.
    text = " ".join(re.sub(r"[?.!।\"“”]+", " ", text.replace("’", "'")).split())
    for full in (n for id, n in graph.name.items() if graph.kind[id] == "university"):
        whole = r"\W+(?:and\W+)?".join(w for w in _words(full) if w.lower() != "and")
        text = re.sub(rf"\b{whole}\b", "UNIVERSITY", text, flags=re.I)
    text = re.sub(rf"\b{re.escape(graph.university_id)}\b", "UNIVERSITY", text, flags=re.I)
    text = re.sub(r"UNIVERSITY\s*\(\s*UNIVERSITY\s*\)", "UNIVERSITY", text)
    text = re.sub(r"\bUNIVERSITY\s*,", "UNIVERSITY", text)
    for pattern in _ASKED:
        if not (m := pattern.fullmatch(text)):
            continue
        parts = m.groupdict()
        after, link = parts.get("after"), (parts.get("link") or "").lower()
        name = _DROPPED.sub("", after or parts["before"]).strip(" ',")
        word = (parts.get("kind2") if after else parts["kind"]).lower()
        kind = _KINDS.get(word) or _KINDS[word.rstrip("s")]
        if not name or "UNIVERSITY" in name or (link == "for" and name == "me"):
            continue
        # "Is it a department?", and "information of the physics department".
        if not after and re.search(r"^(?:it|this|that)$|\b(?:of|for|the)\b", name, re.I):
            if name != "IT" or question.isupper():
                continue
        name = re.sub(r"\bIT\b", "information technology", name)
        if parts.get("available") and kind == "office":
            continue
        # "Any female faculty", "a faculty named Rahman": here it means teachers.
        article = (parts.get("article") or "").lower()
        if kind == "faculty" and (link != "of" if after else article not in ("a", "the")):
            continue
        return kind, _SPELLINGS.get(word, word), name, kind == "faculty" and not after
    return None


def _name_words(name: str) -> list[str]:
    """A name's words in one spelling, without the ones that only say its kind."""
    name = re.sub(r"['’]s?\b", "", name.lower())
    name = re.sub(r"\bbio[\s-]+medical\b", "biomedical", name)
    words = [_SPELLINGS.get(word, word) for word in _words(name)]
    words = ["engineering" if _misspelt(word, "engineering") else word for word in words]
    return [word for word in words if word not in _SMALL]


def _alike(asked: str, word: str) -> bool:
    """Equal, or one is a part of the other: mech(anical), (tele)communication."""
    short, long = sorted((asked, word), key=len)
    return short == long or (
        len(short) >= 4
        and long.startswith(short)
        # Never the other way round: biochemistry is not chemistry.
        or len(asked) >= 8
        and word.endswith(asked)
    )


def _misspelt(asked: str, word: str) -> bool:
    return len(asked) >= 5 and SequenceMatcher(None, asked, word).ratio() >= 0.78


class _Finder:
    """Finds what a name stands for among a graph's units and offices."""

    def __init__(self, graph: GraphAnswers) -> None:
        self.graph = graph
        self.of_kind = {
            kind: [id for id in graph.kind if graph.kind[id] == kind]
            for kind in ("department", "institute", "faculty", "office")
        }
        self.codes = {
            id: graph.attributes.get((id, "code"), ("",))[0]
            for ids in self.of_kind.values()
            for id in ids
        }
        self.words = {id: _name_words(graph.name[id]) for id in self.codes}
        for id in self.of_kind["office"]:
            self.words[id] = [w for w in self.words[id] if w not in _OFFICE_WORDS]
        self.short = {id: self._short_forms(id) for id in self.codes if id not in self._offices}
        units = ((id, graph.name[id], self.codes[id]) for id in self.short)
        self.patterns = Units(units, typed=True).patterns

    @property
    def _offices(self) -> list[str]:
        return self.of_kind["office"]

    def _short_forms(self, id: str) -> set[str]:
        """Its code, and its initials with and without "Institute". Nobody calls a
        faculty by its initials, and they would claim other names, such as ECE."""
        if self.graph.kind[id] == "faculty":
            return {self.codes[id].lower()} - {""}
        words = [w for w in _words(self.graph.name[id].lower()) if w not in ("and", "of", "the")]
        bare = [w for w in words if w not in _SMALL]
        forms = {self.codes[id].lower(), *("".join(w[0] for w in ws) for ws in (words, bare))}
        return {form for form in forms if len(form) > 1}

    def settle(self, name: str, kind: str) -> tuple[str, list[str]]:
        """What can be said of a name, and the units to say it with:
        "yes", "other", "closest", "no" or "unknown"."""
        if m := re.fullmatch(r"(.+?)\s*\((.+)\)", name):  # "Civil Engineering (CE)"
            inside, outside = self.settle(m[2], kind), self.settle(m[1], kind)
            sure = [r for r in (outside, inside) if r[0] in ("yes", "other")]
            if len(sure) == 2 and sure[0] != sure[1]:
                return "unknown", []
            return sure[0] if sure else outside
        if "(" in name or ")" in name:
            return "unknown", []
        if unit := self._named(name, kind) or self._begins(name, kind):
            return "yes", [unit]
        for other in ("department", "institute", "faculty"):
            if other != kind and (unit := self._named(name, other)):
                return "other", [unit]

        words = _name_words(name)
        telling = [w for w in words if w not in _GENERIC]
        near = self._near(name, telling, kind)
        office = self.office(name)
        if office and telling and set(near) <= {office}:
            return "other", [office]
        if not telling:  # "information technology" is an institute's
            for other in ("department", "institute", "faculty"):
                if other != kind and len(words) > 1 and (unit := self._begins(name, other)):
                    return "other", [unit]
            return "unknown", []
        known = {w for w in telling if self._units_with(w)}
        subjects = {w for w in telling if w not in known and w in _SUBJECTS}
        rest = set(telling) - known - subjects
        misspelt = {w for w in rest if self._units_with(w, _misspelt)}
        if rest - misspelt and not (near and len(words) == 1):
            return "unknown", []
        if subjects:
            return "no", [id for id in near if id not in self._offices]
        return "closest", near

    def _named(self, name: str, kind: str) -> str | None:
        """The unit with this name, code or initials, or a short form people use."""
        words, plain = _name_words(name), name.lower()
        for id in self.of_kind[kind]:
            if plain in self.short[id] or (words and set(words) == set(self.words[id])):
                return id
        whole = f"{name} department"
        for id in self.of_kind[kind]:
            m = self.patterns[id].match(whole)
            if m and m.end() >= len(name):
                return id
        return None

    def _begins(self, name: str, kind: str) -> str | None:
        """The one unit that starts like this and has every word: "urban planning"."""
        words = _name_words(name)
        if not words:
            return None
        hits = [
            id
            for id in self.of_kind[kind]
            if all(any(_alike(w, part) for part in self.words[id]) for w in words)
        ]
        if len(hits) == 1 and _alike(words[0], self.words[hits[0]][0]):
            return hits[0]
        return None

    def _units_with(self, word: str, same=_alike) -> list[str]:
        return [
            id
            for id, own in self.words.items()
            if any(same(word, part) for part in own if part not in _GENERIC)
        ]

    def _near(self, name: str, telling: list[str], kind: str) -> list[str]:
        """Units sharing the most telling words, those of the kind asked about first."""
        score: dict[str, int] = {}
        for word in telling:
            for id in self._units_with(word) or (
                [] if word in _SUBJECTS else self._units_with(word, _misspelt)
            ):
                score[id] = score.get(id, 0) + 1
        plain = name.lower()
        if not score and len(plain) > 1:  # "CS" and "EE"
            score = {
                id: 1
                for id, forms in self.short.items()
                if any(form.startswith(plain) for form in forms)
            }
        best = [id for id in score if score[id] == max(score.values())]
        return sorted(best, key=lambda id: self.graph.kind[id] != kind)

    def office(self, name: str, *, center: bool = False) -> str | None:
        """The one office called this. A word of a long name is not enough, and an
        "exam center" is a place, not the office that runs the exams."""
        words = [w for w in _name_words(name) if w not in _OFFICE_WORDS]
        hits = [
            id
            for id in self._offices
            if words
            and (set(words) == set(self.words[id]) or not set(words) <= _GENERIC | _NO_OFFICE)
            and 2 * len(words) >= len(self.words[id])
            and all(any(_alike(word, part) for part in self.words[id]) for word in words)
            and (not center or re.search(r"\bcent(?:er|re)\b", self.graph.name[id], re.I))
        ]
        return hits[0] if len(hits) == 1 else None


class _Sayer:
    """Writes the sentences in one language, each with its source."""

    MONTHS = ("জানুয়ারি ফেব্রুয়ারি মার্চ এপ্রিল মে জুন জুলাই আগস্ট সেপ্টেম্বর অক্টোবর নভেম্বর ডিসেম্বর").split()
    DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")

    def __init__(self, graph: GraphAnswers, bangla: bool) -> None:
        self.graph, self.bangla = graph, bangla
        self.out = _Writer(graph.name)

    def _mark(self, unit: str) -> str:
        return self.out.cite(self.graph.source[unit], unit)

    def __call__(
        self, what: str, kind: str, unit: str = "", *, count: int = 0, asked: str = "", names=""
    ) -> None:
        one, many = _NAMES[self.bangla][kind]
        found = _NAMES[self.bangla][self.graph.kind[unit]][0] if unit else ""
        subject = found if what == "other" else one
        self.out.lines.append(
            _SAY[self.bangla][what].format(
                uni=self.graph.university_id.upper(),
                name=self.graph.name.get(unit, ""),
                mark=self._mark(unit) if unit else "",
                a="an" if subject[0] in "aeiou" else "a",
                kind=one,
                kinds=many if count != 1 else one,
                found=found,
                asked=asked,
                names=names,
                count=str(count).translate(self.DIGITS) if self.bangla else count,
            )
        )

    def names(self, units: list[str]) -> str:
        kinds = _NAMES[self.bangla]
        return ", ".join(
            f"{self.graph.name[id]} ({kinds[self.graph.kind[id]][0]}) {self._mark(id)}"
            for id in units[:4]
        )

    def item(self, unit: str) -> None:
        self.out.lines.append(f"- {self.graph.name[unit]} {self._mark(unit)}")

    def answer(self, question: str, started: float) -> Answer:
        if not self.bangla:
            return self.out.answer(question, started)

        def when(day: date) -> str:
            text = _SAY[True]["read"].format(
                day=day.day, month=self.MONTHS[day.month - 1], year=day.year
            )
            return text.translate(self.DIGITS)

        return self.out.answer(question, started, when)
