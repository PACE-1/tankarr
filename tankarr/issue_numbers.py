"""The issues a comic run really has, as its catalogue lists them.

A count says how many issues there are, not which: Civil War II is #0 to #8,
and a title that went back to its old numbering runs from #789 to #801.
"""

from __future__ import annotations

from typing import Any

#: "DC One Million" gave its issues the number 1 000 000: no sequence reaches it.
_HIGHEST = 9_999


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
