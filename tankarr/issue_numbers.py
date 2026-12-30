"""The issues a comic run really has, as its catalogue lists them.

A count says how many issues there are, not which: Civil War II is #0 to #8,
and a title that went back to its old numbering runs from #789 to #801.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

#: "DC One Million" gave its issues the number 1 000 000: no sequence reaches it.
_HIGHEST = 9_999


def is_one_shot(manga: dict[str, Any], metadata: dict[str, Any] | None) -> bool:
    """Whether the run is one issue, which releases often do not number."""

    count = (metadata or {}).get("chapter_count")
    if manga.get("expected_count_unit_override") == "chapter":
        count = manga.get("expected_count_override") or count
    return str(count) == "1"


def listed_issues(metadata: dict[str, Any] | None) -> set[Decimal]:
    """The numbers the catalogue lists, as far as they are numbers."""

    labels = (metadata or {}).get("issue_numbers")
    numbers = set()
    for label in labels if isinstance(labels, list) else ():
        try:
            number = Decimal(str(label))
        except InvalidOperation:
            continue
        if number.is_finite():
            numbers.add(number)
    return numbers


def expected_issues(
    metadata: dict[str, Any] | None, count: object = None
) -> list[int] | None:
    """The whole issue numbers to expect, or None without a list of them.

    ``count`` is the number of issues the series is set to. A lower one takes
    the first issues of the list, a higher one goes on after its last.
    """

    labels = (metadata or {}).get("issue_numbers")
    if not isinstance(labels, list):
        return None
    numbers = sorted(
        {
            int(label)
            for label in map(str, labels)
            if label.isascii() and label.isdigit() and int(label) <= _HIGHEST
        }
    )
    if not numbers:
        return None
    try:
        total = int(str(count))
    except ValueError:
        return numbers
    if total <= 0:
        return numbers
    # The list may hold "1.MU" and "½" as well: they are part of the count.
    if total < len(labels):
        return numbers[:total]
    last = numbers[-1]
    return [*numbers, *range(last + 1, last + 1 + total - len(labels))]
