"""Remember the searches of one Wanted pass, and count what they cost.

One series asks the same "Title Publisher" question for every missing chapter
and again for its books, and each question goes out to every indexer. Inside a
pass an identical question is answered from memory. A person's search runs in
its own task, so it never sees these answers.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from time import monotonic
from typing import Any

#: Searches one series may cost the indexers in one pass. Slots that do not
#: fit stay unasked and go first in the next pass.
MAX_QUERIES_PER_SERIES = 40
#: Shorter than the 15 minutes a found release stays grabbable.
ANSWER_LIFETIME_SECONDS = 600


@dataclass
class SearchMemo:
    answers: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = field(
        default_factory=dict
    )
    queries: int = 0
    #: A search of this series raised, or an indexer could not answer it.
    failed: bool = False

    @property
    def spent(self) -> bool:
        return self.queries >= MAX_QUERIES_PER_SERIES

    def recall(self, key: tuple[Any, ...]) -> dict[str, Any] | None:
        seen, answer = self.answers.get(key, (0.0, None))
        if answer is None or monotonic() - seen > ANSWER_LIFETIME_SECONDS:
            return None
        return _copy(answer)

    def remember(self, key: tuple[Any, ...], answer: dict[str, Any]) -> None:
        self.answers[key] = (monotonic(), _copy(answer))

    def forget_answers(self) -> None:
        """A grab changed what is taken: ask again rather than grab twice."""

        self.answers.clear()

    def next_series(self) -> None:
        self.answers.clear()
        self.queries = 0
        self.failed = False


def _copy(answer: dict[str, Any]) -> dict[str, Any]:
    # The pickers annotate releases in place; each caller gets its own.
    return {**answer, "results": [dict(item) for item in answer["results"]]}


_current: ContextVar[SearchMemo | None] = ContextVar("search_memo", default=None)


def current_memo() -> SearchMemo | None:
    return _current.get()


def remembers_searches[**P, T](
    function: Callable[P, Awaitable[T]],
) -> Callable[P, Awaitable[T]]:
    """Give one Wanted pass its own memo."""

    @wraps(function)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        token = _current.set(SearchMemo())
        try:
            return await function(*args, **kwargs)
        finally:
            _current.reset(token)

    return wrapper
