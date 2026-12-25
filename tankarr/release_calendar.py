"""The release calendar: dated volumes of the library, with their state.

Only publisher dates appear here (``release_slot``). The date a scan was
uploaded never does, and neither does a volume without a date.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from tankarr.database import Database
from tankarr.release_slots import slot_state, today_utc
from tankarr.series_units import load_series_units


def calendar_entries(
    database: Database,
    start: date,
    end: date,
    wanted: list[dict[str, Any]],
    *,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Single volumes in each series' own language, from ``start`` to ``end``.

    ``wanted`` is the Wanted list, the one place that decides what is searched
    for: the calendar never disagrees with it.
    """

    today = today or today_utc()
    queued = {
        (entry["manga"]["id"], str(row.get("volume"))): bool(row.get("queue_status"))
        for entry in wanted
        for row in entry["chapters"]
        if row.get("volume") and not row.get("chapter")
    }
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT s.manga_id, m.title, s.number, s.language, s.release_date,
                   s.confidence
            FROM release_slot s JOIN manga m ON m.id = s.manga_id
            WHERE s.unit = 'volume' AND s.edition = 'single'
              AND s.language = m.preferred_language
              AND s.release_date BETWEEN ? AND ?
            ORDER BY s.release_date, m.title COLLATE NOCASE, CAST(s.number AS REAL)
            """,
            (start.isoformat(), end.isoformat()),
        ).fetchall()
    # Only a book already out can be on disk without being in Wanted.
    owned = {
        (manga_id, book["volume"])
        for manga_id in sorted(
            {
                row["manga_id"]
                for row in rows
                if row["release_date"] <= today.isoformat()
                and (row["manga_id"], row["number"]) not in queued
            }
        )
        for book in load_series_units(database, manga_id)["books"]
        if book["owned"]
    }
    entries = []
    for row in rows:
        key = (row["manga_id"], row["number"])
        entries.append(
            {
                "manga_id": row["manga_id"],
                "title": row["title"],
                "volume": row["number"],
                "language": row["language"],
                "release_date": row["release_date"],
                "state": slot_state(
                    row["release_date"],
                    row["confidence"],
                    today=today,
                    imported=key in owned,
                    grabbed=queued.get(key, False),
                    wanted=key in queued,
                ),
            }
        )
    return entries
