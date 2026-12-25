"""Dated editions of a work, as the catalogue lists them.

One row is one book on sale (or announced): a language, an edition, a medium
and a date. Editions stay apart because their numbers mean different things:
omnibus 3 and volume 3 are different books. Dates come from the publisher's
catalogue entry and are never derived from a scan's upload date.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from tankarr.languages import SUPPORTED_LANGUAGE_CODES

if TYPE_CHECKING:
    from tankarr.database import Database

SOURCE = "mangabaka"
# A series that returns every cycle because another catalogue failed must not
# ask for its editions every five minutes.
RECHECK_AFTER = timedelta(hours=24)
UPCOMING_CHECKED_KEY = "_published_works_upcoming_checked_at"

COLUMNS = (
    "work_id",
    "collection_id",
    "unit",
    "number",
    "edition",
    "edition_name",
    "medium",
    "language",
    "title",
    "publisher",
    "release_date",
    "isbn",
    "url",
)


def edition_kind(name: object) -> str:
    """Map a catalogue's edition name to the kinds Tankarr keeps apart."""

    text = " ".join(str(name or "").casefold().replace("-", " ").split())
    if text == "standard edition":
        return "single"
    if "box set" in text:
        return "box_set"
    if "omnibus" in text or "in 1" in text:
        return "omnibus"
    return "other"


def language_code(value: object) -> str:
    """The catalogue's language as Tankarr writes it; ``""`` when unknown."""

    code = str(value or "").strip().casefold()
    code = {
        "zh-hans": "zh",
        "zh-hans-cn": "zh",
        "zh-hant": "zh-hk",
        "zh-hant-hk": "zh-hk",
        "zh-hant-tw": "zh-hk",
        "tl": "fil",
        "ja-latn": "ja-ro",
        "ko-latn": "ko-ro",
        "zh-latn": "zh-ro",
    }.get(code, code)
    return code if code in SUPPORTED_LANGUAGE_CODES else ""


def _iso_date(value: object) -> str | None:
    try:
        return date.fromisoformat(str(value or "")[:10]).isoformat()
    except ValueError:
        return None


def rows_from_work(work: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten one catalogue work into a row per edition that contains it."""

    work_id = str(work.get("id") or "").strip()
    number = str(work.get("sequence_string") or "").strip()
    if not work_id or not number:
        return []
    isbn = next(
        (
            str(item.get("id") or "").replace("-", "").strip()
            for item in work.get("identifiers") or []
            if isinstance(item, dict)
            and str(item.get("name") or "").casefold().startswith("isbn")
        ),
        "",
    )
    url = next(
        (
            str(item.get("link") or "")
            for item in work.get("links") or []
            if isinstance(item, dict)
            and str(item.get("link") or "").startswith(("https://", "http://"))
        ),
        "",
    )
    rows = []
    for collection in work.get("collections") or []:
        if not isinstance(collection, dict):
            continue
        unit = str(collection.get("type") or "")
        language = language_code((collection.get("language") or {}).get("iso"))
        if unit not in {"volume", "chapter"} or not language:
            continue
        edition_name = str((collection.get("edition") or {}).get("name") or "")
        medium = str(collection.get("medium") or "")
        rows.append(
            {
                "work_id": work_id,
                "collection_id": str(collection.get("id") or ""),
                "unit": unit,
                "number": number,
                # An extra ("fan book 1") shares the numbers of the books but
                # is not one of them.
                "edition": edition_kind(edition_name)
                if str(work.get("count_type") or "main") == "main"
                else "other",
                "edition_name": edition_name,
                "medium": "digital" if medium == "digital" else "print",
                "language": language,
                "title": str(collection.get("title") or ""),
                "publisher": str((collection.get("publisher") or {}).get("name") or ""),
                "release_date": _iso_date(work.get("release_date")),
                "isbn": isbn or None,
                "url": url or None,
            }
        )
    return rows


def _write(connection, manga_id: str, rows: Iterable[dict[str, Any]], now: str) -> None:
    names = ("manga_id", "source", *COLUMNS, "updated_at")
    connection.executemany(
        f"INSERT OR REPLACE INTO published_work ({', '.join(names)}) "
        f"VALUES ({', '.join('?' * len(names))})",
        ((manga_id, SOURCE, *(row[column] for column in COLUMNS), now) for row in rows),
    )


def works_due(
    database: Database, manga_id: str, external_id: str, now: datetime | None = None
) -> bool:
    with database.connect() as connection:
        row = connection.execute(
            "SELECT external_id, checked_at FROM published_work_check "
            "WHERE manga_id=? AND source=?",
            (manga_id, SOURCE),
        ).fetchone()
    if row is None or row["external_id"] != external_id:
        return True
    before = (now or datetime.now(UTC)) - RECHECK_AFTER
    return datetime.fromisoformat(row["checked_at"]) < before


def series_without_works(database: Database) -> list[tuple[str, str]]:
    """Matched series whose editions have never been read."""

    with database.connect() as connection:
        rows = connection.execute(
            "SELECT DISTINCT r.manga_id, r.external_id "
            "FROM metadata_source_record r "
            "LEFT JOIN published_work_check c "
            "ON c.manga_id=r.manga_id AND c.source=r.source "
            "WHERE r.source=? AND r.entity_key='' AND c.manga_id IS NULL",
            (SOURCE,),
        ).fetchall()
    return [(row["manga_id"], row["external_id"]) for row in rows]


def replace_works(
    database: Database, manga_id: str, external_id: str, works: list[dict[str, Any]]
) -> int:
    """Store a complete answer for one series; editions it dropped disappear."""

    rows = [row for work in works for row in rows_from_work(work)]
    now = datetime.now(UTC).isoformat()
    with database.connect() as connection:
        connection.execute(
            "DELETE FROM published_work WHERE manga_id=? AND source=?",
            (manga_id, SOURCE),
        )
        _write(connection, manga_id, rows, now)
        connection.execute(
            "INSERT OR REPLACE INTO published_work_check "
            "(manga_id, source, external_id, checked_at) VALUES (?, ?, ?, ?)",
            (manga_id, SOURCE, external_id, now),
        )
    return len(rows)


def add_upcoming_works(database: Database, works: list[dict[str, Any]]) -> set[str]:
    """Merge the catalogue-wide upcoming list into the series Tankarr follows."""

    by_series: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for work in works:
        by_series[str(work.get("series_id") or "")].extend(rows_from_work(work))
    now = datetime.now(UTC).isoformat()
    touched: set[str] = set()
    with database.connect() as connection:
        known = connection.execute(
            "SELECT manga_id, external_id FROM published_work_check WHERE source=?",
            (SOURCE,),
        ).fetchall()
        for item in known:
            if rows := by_series.get(item["external_id"]):
                _write(connection, item["manga_id"], rows, now)
                touched.add(item["manga_id"])
    return touched


def list_works(database: Database, manga_id: str) -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            "SELECT * FROM published_work WHERE manga_id=? "
            "ORDER BY language, unit, edition, release_date, number, medium",
            (manga_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def released_volume_count(
    database: Database, manga_id: str, language: str, today: date | None = None
) -> int | None:
    """The highest single volume on sale in ``language``, or ``None``."""

    limit = (today or datetime.now(UTC).date()).isoformat()
    numbers = [
        int(row["number"])
        for row in list_works(database, manga_id)
        if row["unit"] == "volume"
        and row["edition"] == "single"
        and row["language"] == language
        and row["release_date"]
        and row["release_date"] <= limit
        and row["number"].isdecimal()
    ]
    return max(numbers, default=0) or None
