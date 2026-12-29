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
    missing: dict[str, set[str]] = defaultdict(set)
    indexed: set[str] = set()
    languages: dict[str, str | None] = {}
    for row in inventory(database, manga_id):
        series = str(row["manga_id"])
        if series not in languages:
            languages[series] = _series_language(database, series)
        if languages[series] is None or row.get("language") not in {
            None,
            languages[series],
        }:
            # A translated copy or another language's edition of a book is
            # not the book the reader navigates; comics have no chapters.
            continue
        if without_chapters(row, records) or navigation(row, records):
            indexed.add(series)
            continue
        missing[series].add(str(row["volume"] or "?"))

    def order(number):
        try:
            return (0, float(number), number)
        except ValueError:
            return (1, 0.0, number)

    # Only a series whose chapters someone has started to index: one indexed
    # book elsewhere in the library says nothing about this series.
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
        if mid in indexed
    }


def _series_language(database: Any, manga_id: str) -> str | None:
    """The series' language, or None for a series without chapters (comics)."""

    from tankarr.series_category import is_comic

    try:
        manga = database.get_manga(manga_id, include_logical_counts=False)
    except KeyError:
        return None
    metadata = (database.get_series_metadata(manga_id) or {}).get("data") or {}
    if is_comic(manga, metadata):
        return None
    return str(manga.get("preferred_language") or "") or None
