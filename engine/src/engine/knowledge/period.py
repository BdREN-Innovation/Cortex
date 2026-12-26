"""Which part of an index a search looks at: what is recent, or what is past.

Nothing is moved when it gets old. Every passage keeps the day it was posted, and
where the line falls is decided when a question is asked. What has no date, such
as a fee table, is never past.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Period:
    # The first day that counts as recent.
    since: date
    past: bool = False

    def holds(self, published: str) -> bool:
        return self.past == bool(published and published < self.since.isoformat())


_period: ContextVar[Period | None] = ContextVar("period", default=None)


def current() -> Period | None:
    return _period.get()


@contextmanager
def looking_in(period: Period | None) -> Iterator[None]:
    """Limit every search made inside to one period.

    Not an argument of `retrieve`, because retrievers are wrapped in others that
    would each have to pass it on, and one that forgot would search everything.
    """
    token = _period.set(period)
    try:
        yield
    finally:
        _period.reset(token)
