"""Answer questions about people and departments from a university's graph.

    GraphAnswers.open(path).answer("Who heads CSE?")  -> Answer, or None

There is no model here. A question is answered only when every word of it is
understood: a unit, a person, or one of the words below. One word left over
("former", "2015", "students", "fee") and the answer is None, so the question
goes on to the document index rather than getting an answer to a different one.

Every sentence carries [n] markers, and each marker is a page and its words.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import date
from pathlib import Path

from engine.contracts.answers import Answer, Citation
from engine.contracts.documents import make_doc_id
from engine.knowledge.graph import Source

MAX_SAME_NAME = 5  # more matches than this and the name was too vague to answer

# Phrases first, in this order; each becomes one of the flags used in `answer`.
_PHRASES = [
    (r"\be-mail", "email"),
    (r"['’]s?\b", " "),
    (r"&", " and "),
    (r"\beng\b", "engineering"),
    (r"\bhow (?:can|do|to|could|should)(?: (?:i|we))? (?:contact|reach)\b", " contact "),
    (r"\b(?:phone|mobile|telephone|cell|contact) numbers?\b", " phone "),
    (r"\bhow many\b|\b(?:total )?number of\b", " COUNT "),
    (r"\b(?:faculty|teaching) (?:members?|staff)\b|\bteachers?\b", " PEOPLE "),
    (r"\bassociate professors?\b", " ASSOCIATE "),
    (r"\bassistant professors?\b", " ASSISTANT "),
    (r"\bprofessors\b", " PROFESSOR "),
    (r"\blecturers?\b", " LECTURER "),
    (r"\bvice[ -]chancellor\b|\bvc\b", " VICE_CHANCELLOR "),
    (r"\bregistrar\b", " REGISTRAR "),
]
_WORDS = {
    **dict.fromkeys("head heads headed chairman chairperson chair".split(), "HEAD"),
    "heads": "HEADS",
    "dean": "DEAN",
    "deans": "DEANS",
    "director": "DIRECTOR",
    "email": "EMAIL",
    "emails": "EMAIL",
    "mail": "EMAIL",
    "phone": "PHONE",
    "mobile": "PHONE",
    "telephone": "PHONE",
    "room": "ROOM",
    "contact": "CONTACT",
    **dict.fromkeys("rank designation position title post".split(), "RANK"),
    "department": "DEPARTMENT",
    "dept": "DEPARTMENT",
    "departments": "DEPARTMENTS",
    "faculty": "FACULTY",
    "faculties": "FACULTIES",
    "institute": "INSTITUTE",
    "institutes": "INSTITUTES",
    **dict.fromkeys("work works working belong belongs".split(), "WORK"),
    "who": "WHO",
    "whos": "WHO",
    "professor": "TITLE",
}
_IGNORED = set(
    """a address all an and are at be belongs by can could current currently details do does find
    for get give has have i in info information is know list me my name names now of official
    please show tell that the there this to under university us want we what which whom whose
    with about part""".split()
)
_HONORIFICS = {"dr", "prof", "professor", "engr", "mr", "mrs", "ms", "sir", "phd"}
_COMMON_FIRST = {"md", "mst", "mohammad", "muhammad", "mohammed"}
_RANKS = {
    "PROFESSOR": "Professor",
    "ASSOCIATE": "Associate Professor",
    "ASSISTANT": "Assistant Professor",
    "LECTURER": "Lecturer",
}
_KEYS = {
    "EMAIL": ["email"],
    "PHONE": ["phone"],
    "ROOM": ["room"],
    "CONTACT": ["email", "phone"],
    "RANK": ["rank", "position"],
}
_POSITIONS = {"VICE_CHANCELLOR": "vice chancellor", "REGISTRAR": "registrar"}
# Posts that say nothing until the unit is named.
_UNIT_POSTS = {"Department Head", "Dean of Faculty", "Director"}
_LISTS = {"DEPARTMENTS": "department", "FACULTIES": "faculty", "INSTITUTES": "institute"}
_FLAGS = {"COUNT", "PEOPLE", *_RANKS, *_POSITIONS, *_WORDS.values()}
# A word that only names the kind of thing it stands beside.
_HARMLESS = {"WHO", "DEPARTMENT", "INSTITUTE", "TITLE"}


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.replace("&", " and "))


def _unit_words(name: str) -> tuple[str, ...]:
    """A unit's name as the words people use for it, without its kind."""
    words = ["engineering" if w == "eng" else w for w in _words(name.lower())]
    return tuple(w for w in words if w not in _IGNORED | {"department", "faculty", "institute"})


def _same_word(asked: str, word: str) -> bool:
    """Equal, or one is the start of the other: math(ematics), environment(al)."""
    return asked == word or (
        min(len(asked), len(word)) >= 4 and (word.startswith(asked) or asked.startswith(word))
    )


def _as_of(read: date) -> str:
    return f"As of {read.day} {read:%B %Y}, when the website was read."


class _Writer:
    """Collects sentences and numbers the sources they rest on."""

    def __init__(self, names: dict[str, str]) -> None:
        self.names = names
        self.lines: list[str] = []
        self.sources: dict[Source, tuple[int, str]] = {}

    def cite(self, source: Source, subject: str) -> str:
        number, _ = self.sources.setdefault(source, (len(self.sources) + 1, self.names[subject]))
        return f"[{number}]"

    def answer(
        self,
        question: str,
        started: float,
        when: Callable[[date], str] = _as_of,
    ) -> Answer:
        dates = sorted({source.fetched_at[:10] for source in self.sources})
        read = date.fromisoformat(dates[0])
        text = "\n".join(self.lines)
        return Answer(
            question=question,
            text=f"{text}\n\n{when(read)}",
            citations=[
                Citation(
                    doc_id=make_doc_id(source.url),
                    chunk_id="",
                    canonical_url=source.url,
                    title=title,
                    quote=source.quote,
                )
                for source, (_, title) in self.sources.items()
            ],
            model="graph",
            provider="graph",
            latency_ms=int((time.monotonic() - started) * 1000),
        )


class GraphAnswers:
    def __init__(
        self,
        university_id: str,
        entities: Iterable[tuple[str, str, str, Source]],
        attributes: Iterable[tuple[str, str, str, Source]],
        relationships: Iterable[tuple[str, str, str, Source]],
    ) -> None:
        self.university_id = university_id
        self.kind, self.name, self.source = {}, {}, {}
        for id, kind, name, source in entities:
            self.kind[id], self.name[id], self.source[id] = kind, name, source
        self.attributes = {(id, key): (value, source) for id, key, value, source in attributes}
        self.outgoing = defaultdict(list)  # (subject, relation) -> [(object, source)]
        self.incoming = defaultdict(list)  # (object, relation) -> [(subject, source)]
        for subject, relation, object, source in relationships:
            self.outgoing[subject, relation].append((object, source))
            self.incoming[object, relation].append((subject, source))
        self.people = {
            id: [w for w in _words(name.lower()) if w not in _HONORIFICS]
            for id, name in self.name.items()
            if self.kind[id] == "person"
        }
        self.unit_words = {
            id: _unit_words(name)
            for id, name in self.name.items()
            if self.kind[id] in _LISTS.values()
        }
        self.codes = {
            value.lower(): id for (id, key), (value, _) in self.attributes.items() if key == "code"
        }

    @classmethod
    def open(cls, path: str | Path) -> GraphAnswers:
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"No graph at {path}")
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            universities = [
                row[0] for row in db.execute("SELECT DISTINCT university_id FROM entities")
            ]
            if len(universities) != 1:
                raise ValueError(f"{path} must hold exactly one university, not {universities}")

            def rows(columns: str, table: str) -> list[tuple]:
                query = (
                    f"SELECT {columns}, source_url, quote, fetched_at FROM {table} ORDER BY rowid"
                )
                return [(*row[:3], Source(*row[3:])) for row in db.execute(query)]

            return cls(
                universities[0],
                rows("id, type, name", "entities"),
                rows("entity_id, key, value", "attributes"),
                rows("subject_id, relation, object_id", "relationships"),
            )
        finally:
            db.close()

    # ── understanding the question ─────────────────────────────────────────
    def _read(self, question: str) -> tuple[set[str], list[str]]:
        """The flags in a question, and its other words in lower case."""
        # Only a code typed in capitals can be ME; "me" is the pronoun.
        shouted = question.upper() == question
        for code, unit in self.codes.items():
            if code in _IGNORED and not shouted:
                question = re.sub(rf"\b{code.upper()}\b", f" {self.name[unit]} ", question)
        text = question.lower()
        for name in (n for id, n in self.name.items() if self.kind[id] == "university"):
            whole = r"\W+(?:and\W+)?".join(w for w in _words(name.lower()) if w != "and")
            text = re.sub(rf"\b{whole}\b", " ", text)
        text = re.sub(rf"\b{re.escape(self.university_id)}\b", " ", text)
        for pattern, flag in _PHRASES:
            text = re.sub(pattern, flag, text)
        flags, words = set(), []
        for word in re.findall(r"[^\W_]+(?:_[A-Z]+)?", text):
            if word in _FLAGS:
                flags.add(word)
            elif word in _WORDS:
                flags.add(_WORDS[word])
            elif word not in _IGNORED:
                words.append(word)
        return flags, words

    def _take_units(self, words: list[str], kinds: set[str]) -> tuple[list[str], list[str]]:
        """Units named in full or by code, and the words that are left."""
        names = {w: id for id, w in self.unit_words.items() if self.kind[id] in kinds}
        for code, id in self.codes.items():
            if self.kind[id] in kinds:
                names.setdefault((code,), id)
        found = []
        for name in sorted(names, key=len, reverse=True):
            for start in range(len(words) - len(name) + 1):
                if tuple(words[start : start + len(name)]) == name:
                    found.append(names[name])
                    words = words[:start] + words[start + len(name) :]
                    break
        return list(dict.fromkeys(found)), words

    def _guess_unit(self, words: list[str], kinds: list[str]) -> str | None:
        """The one unit whose name starts like this and holds every word.

        Starting alike matters: "head of research" is not the institute whose
        name happens to end in Research.
        """
        for kind in kinds:
            ids = [id for id in self.unit_words if self.kind[id] == kind]
            for same in (str.__eq__, _same_word):
                hits = [
                    id
                    for id in ids
                    if self.unit_words[id]
                    and same(words[0], self.unit_words[id][0])
                    and all(any(same(w, part) for part in self.unit_words[id]) for w in words)
                ]
                if len(hits) == 1:
                    return hits[0]
                if hits:
                    return None
        return None

    def _find_people(self, words: list[str]) -> list[str]:
        """People whose name holds all these words; an exact name beats a longer one."""
        words = [w for w in words if w not in _HONORIFICS]
        if not any(len(w) >= 3 and w not in _COMMON_FIRST for w in words):
            return []

        def core(name: list[str]) -> list[str]:
            return [w for w in name if w not in _COMMON_FIRST]

        hits = [id for id, name in self.people.items() if set(words) <= set(name)]
        exact = [id for id in hits if core(self.people[id]) == core(words)]
        hits = exact or hits
        return hits if len(hits) <= MAX_SAME_NAME else []

    # ── answering ──────────────────────────────────────────────────────────
    def answer(self, question: str) -> Answer | None:
        """An answer with citations, or None when the graph does not hold one."""
        started = time.monotonic()
        flags, words = self._read(question)
        out = _Writer(self.name)
        if not self._respond(flags, words, out):
            return None
        return out.answer(question, started)

    def _respond(self, flags: set[str], words: list[str], out: _Writer) -> bool:
        kinds = ["department", "institute", "faculty"]
        if flags & {"DEAN", "DEANS"}:
            kinds = ["faculty"]
        elif "DIRECTOR" in flags:
            kinds = ["institute"]
        elif "DEPARTMENTS" in flags:
            kinds = ["faculty"]
        units, words = self._take_units(words, set(kinds))
        people = []
        if words and not units and (unit := self._guess_unit(words, kinds)):
            units, words = [unit], []
        if words:
            people = self._find_people(words)
            if units:
                people = [p for p in people if self._belongs(p, units)]
            if not people:
                return False

        def only(*allowed: str) -> bool:
            return flags <= _HARMLESS | set(allowed)

        keys = list(dict.fromkeys(k for flag in _KEYS if flag in flags for k in _KEYS[flag]))
        if people:
            if not only(*_KEYS, *_RANKS, "HEAD", "HEADS", "DEAN", "DIRECTOR", "FACULTY", "WORK"):
                return False
            if len(people) > 1:
                out.lines.append(f"{len(people)} people match that name:")
            for person in people:
                self._describe(person, keys, "FACULTY" in flags, out)
            return True
        if "TITLE" in flags:  # "professor" with nobody's name after it
            flags = flags - {"TITLE"} | {"PROFESSOR"}
        if units:
            return self._about_units(units, flags, keys, only, out)
        return self._about_university(flags, keys, only, out)

    def _about_units(self, units, flags, keys, only, out: _Writer) -> bool:
        ranks = [_RANKS[f] for f in _RANKS if f in flags]
        kinds = {self.kind[unit] for unit in units}
        if flags & {"HEAD", "HEADS", "DEAN", "DIRECTOR"}:
            if not only(*_KEYS, "HEAD", "HEADS", "DEAN", "DIRECTOR", "FACULTY"):
                return False
            for unit in units:
                self._head_of(unit, keys, out)
            return True
        if len(units) != 1 or keys:
            return False
        [unit] = units
        if (
            "DEPARTMENTS" in flags
            and kinds == {"faculty"}
            and only("DEPARTMENTS", "COUNT", "FACULTY")
        ):
            self._list("department", self.incoming[unit, "PART_OF"], f"in {self.name[unit]}", out)
            return True
        if kinds == {"faculty"}:
            return False
        # "Who are the faculty of CSE" means its teachers; "which faculty" does not.
        teachers = flags & {"PEOPLE", *_RANKS} or (
            "FACULTY" in flags and flags & {"WHO", "COUNT"} or {"WHO", "WORK"} <= flags
        )
        if teachers and only("PEOPLE", "COUNT", "FACULTY", "WORK", *_RANKS):
            self._members(unit, ranks, out)
            return True
        if "FACULTY" in flags and kinds == {"department"} and only("FACULTY", "WORK"):
            [(faculty, source)] = self.outgoing[unit, "PART_OF"]
            out.lines.append(
                f"{self.name[unit]} is in the faculty {self.name[faculty]} "
                f"{out.cite(source, unit)}."
            )
            return True
        return False

    def _about_university(self, flags, keys, only, out: _Writer) -> bool:
        if posts := [flag for flag in _POSITIONS if flag in flags]:
            if not only(*_KEYS, *posts):
                return False
            for post in posts:
                holders = [
                    (id, value, source)
                    for (id, key), (value, source) in self.attributes.items()
                    if key == "position" and value.lower().startswith(_POSITIONS[post])
                ]
                if not holders:
                    return False
                for person, value, source in holders:
                    out.lines.append(
                        f"{self.name[person]} is {value} of {self.university_id.upper()} "
                        f"{out.cite(source, person)}."
                    )
                    self._attributes(person, [k for k in keys if k != "position"], out)
            return True
        for flag, kind in (("HEADS", "department"), ("DEANS", "faculty")):
            if flag in flags and not keys and only(flag, "DEPARTMENTS", "FACULTIES", "FACULTY"):
                for unit in self._units(kind):
                    self._head_of(unit, [], out)
                return True
        asked = [flag for flag in _LISTS if flag in flags]
        if asked and only(*_LISTS, "COUNT"):
            for flag in asked:
                kind = _LISTS[flag]
                rows = [(unit, self.source[unit]) for unit in self._units(kind)]
                self._list(kind, rows, f"at {self.university_id.upper()}", out)
            return True
        return False

    # ── sentences ──────────────────────────────────────────────────────────
    def _units(self, kind: str) -> list[str]:
        return sorted((u for u in self.unit_words if self.kind[u] == kind), key=self.name.get)

    def _belongs(self, person: str, units: list[str]) -> bool:
        links = [*self.outgoing[person, "WORKS_IN"], *self.outgoing[person, "WORKED_IN"]]
        links += self.outgoing[person, "HEADS"]
        return any(unit in units for unit, _ in links)

    def _head_title(self, unit: str) -> str:
        return {"faculty": "Dean", "institute": "Director"}.get(self.kind[unit], "Head")

    def _head_of(self, unit: str, keys: list[str], out: _Writer) -> None:
        heads = self.incoming[unit, "HEADS"]
        if not heads:
            out.lines.append(
                f"The website names no head for {self.name[unit]} "
                f"{out.cite(self.source[unit], unit)}."
            )
        for person, source in heads:
            out.lines.append(
                f"{self.name[person]} is {self._head_title(unit)} of {self.name[unit]} "
                f"{out.cite(source, unit)}."
            )
            self._attributes(person, keys, out)

    def _attributes(self, person: str, keys: list[str], out: _Writer) -> None:
        for key in keys:
            if fact := self.attributes.get((person, key)):
                value, source = fact
                out.lines.append(f"- {key.capitalize()}: {value} {out.cite(source, person)}")
            elif key == "rank":
                out.lines.append(
                    f"- Rank: not given; the website shows only a post "
                    f"{out.cite(self.source[person], person)}"
                )
            elif key != "position":
                out.lines.append(
                    f"- {key.capitalize()}: none on the website "
                    f"{out.cite(self.source[person], person)}"
                )

    def _describe(self, person: str, keys: list[str], with_faculty: bool, out: _Writer) -> None:
        """Who someone is, then either what was asked or everything known."""
        parts = []
        for unit, source in self.outgoing[person, "HEADS"]:
            parts.append(
                f"is {self._head_title(unit)} of {self.name[unit]} {out.cite(source, unit)}"
            )
        rank = self.attributes.get((person, "rank"))
        if rank and not keys:
            parts.append(f"is listed as {rank[0]} {out.cite(rank[1], person)}")
        homeless = True
        for relation in ("WORKS_IN", "WORKED_IN"):
            for unit, source in self.outgoing[person, relation]:
                homeless = False
                past = relation == "WORKED_IN"
                verb = "is retired from" if past else "works in"
                parts.append(f"{verb} {self.name[unit]} {out.cite(source, person)}")
                if with_faculty and self.kind[unit] == "department":
                    [(faculty, link)] = self.outgoing[unit, "PART_OF"]
                    parts.append(
                        f"so is in the faculty {self.name[faculty]} {out.cite(link, unit)}"
                    )
        if homeless:
            parts.append(
                f"has no department on the website {out.cite(self.source[person], person)}"
            )
        out.lines.append(f"{self.name[person]} {', '.join(parts)}.")
        if not keys:
            known = ["position", "email", "phone", "room"]
            keys = [key for key in known if (person, key) in self.attributes]
        post = self.attributes.get((person, "position"), ("",))[0]
        if post in _UNIT_POSTS and self.outgoing[person, "HEADS"]:
            keys = [key for key in keys if key != "position"]  # said above, and of what
        if self.attributes.get((person, "status"), ("",))[0] == "on_leave":
            source = self.attributes[person, "status"][1]
            out.lines.append(f"- On leave {out.cite(source, person)}")
        self._attributes(person, keys, out)

    def _list(self, kind: str, rows: list[tuple[str, Source]], where: str, out: _Writer) -> None:
        plural = {"faculty": "faculties"}.get(kind, f"{kind}s")
        out.lines.append(f"{len(rows)} {plural if len(rows) != 1 else kind} {where}:")
        for unit, source in sorted(rows, key=lambda row: self.name[row[0]]):
            out.lines.append(f"- {self.name[unit]} {out.cite(source, unit)}")

    def _members(self, unit: str, ranks: list[str], out: _Writer) -> None:
        """Current members, by rank if asked, naming those whose rank is not known."""
        listed, unranked = [], []
        for person, source in sorted(
            self.incoming[unit, "WORKS_IN"], key=lambda row: self.name[row[0]]
        ):
            rank = self.attributes.get((person, "rank"))
            if ranks and rank is None:
                unranked.append((person, source))
            elif not ranks:
                title = rank or self.attributes.get((person, "position"))
                listed.append((person, title[0] if title else "", source))
            elif rank[0] in ranks:
                listed.append((person, rank[0], rank[1]))
        what = " or ".join(ranks) if ranks else "teacher"
        out.lines.append(
            f"The website lists {len(listed)} {what}{'' if len(listed) == 1 else 's'} "
            f"in {self.name[unit]}{':' if listed else ' ' + out.cite(self.source[unit], unit) + '.'}"
        )
        for person, title, source in listed:
            suffix = f", {title}" if title and len(ranks) != 1 else ""
            out.lines.append(f"- {self.name[person]}{suffix} {out.cite(source, person)}")
        if unranked:
            names = "; ".join(f"{self.name[p]} {out.cite(s, p)}" for p, s in unranked)
            out.lines.append(f"Not counted, because the website shows a post but no rank: {names}.")
