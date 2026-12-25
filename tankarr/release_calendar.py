"""The release calendar: dated volumes of the library, with their state.

Only publisher dates appear here (``release_slot``). The date a scan was
uploaded never does, and neither does a volume without a date.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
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


def _text(value: str) -> str:
    """RFC 5545 text: separators escaped, no line break of its own."""

    escaped = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return " ".join(escaped.split())


def _fold(line: str) -> str:
    """At most 75 octets per line, never inside a character."""

    lines, current, size = [], "", 0
    for character in line:
        width = len(character.encode("utf-8"))
        if size + width > 75:
            lines.append(current)
            current, size = " ", 1
        current += character
        size += width
    return "\r\n".join([*lines, current])


def icalendar(entries: list[dict[str, Any]], *, now: datetime | None = None) -> str:
    """The entries as all-day events for a calendar application.

    Only title, volume and date: whoever has the feed's address reads this, so
    it does not say which volumes are owned.
    """

    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Tankarr//Release calendar//EN",
        "X-WR-CALNAME:Tankarr releases",
    ]
    for entry in entries:
        day = date.fromisoformat(entry["release_date"])
        # Stable when the date moves, so the event moves instead of doubling.
        identity = f"{entry['manga_id']}:{entry['volume']}:{entry['language']}"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{hashlib.sha256(identity.encode()).hexdigest()[:32]}@tankarr",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
            f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}",
            f"SUMMARY:{_text(entry['title'])} - Volume {_text(entry['volume'])}",
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"
