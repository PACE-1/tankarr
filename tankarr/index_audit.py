"""Books whose chapter jumps are still missing in the Reader."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from tankarr.reader_index import indexes, navigation, without_chapters
from tankarr.reader_scan import inventory


def index_findings(database: Any, manga_id: str | None = None) -> dict[str, list[dict]]:
    """One finding per series. Books verified as having no chapters are complete."""
    records = indexes(database.path.parent)
    if not records:
        # Chapter indexing was never used in this library.
        return {}
    missing: dict[str, list[str]] = defaultdict(list)
    for row in inventory(database):
        if manga_id is not None and row["manga_id"] != manga_id:
            continue
        if without_chapters(row, records) or navigation(row, records):
            continue
        missing[row["manga_id"]].append(str(row["volume"] or "?"))

    def order(number):
        try:
            return (0, float(number), number)
        except ValueError:
            return (1, 0.0, number)

    return {
        mid: [
            {
                "code": "missing_chapter_index",
                "label": "Books without a chapter index: "
                + ", ".join(sorted(numbers, key=order)),
                "book_numbers": sorted(numbers, key=order),
            }
        ]
        for mid, numbers in missing.items()
    }
