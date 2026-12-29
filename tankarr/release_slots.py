"""One row per published volume or chapter: what comes out, where and when.

``release_slot`` joins what the dated editions, the publisher's chapter page
and the calendar all need: series, unit, number, language, edition, date, where
the date comes from and how sure it is. Whether a slot is announced, released,
wanted, grabbed or imported is derived from the date and the library; it is
never stored.

The managed language's single volumes are also copied into the series metadata
as ``volume_releases``. Every reader of the metadata (Wanted, the Library, the
series page) then applies the same dates without a query of its own, and the
copy changes, invalidating their caches, only when a date is set, moves or
arrives.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from tankarr.chapter_map import canonical_label
from tankarr.published_works import SOURCE, list_works

if TYPE_CHECKING:
    from tankarr.database import Database

# The publisher names the day.
EXACT = "exact"
# On sale, but nobody says since when.
RELEASED = "released"
# Listed without a date.
UNKNOWN = "unknown"

ANNOUNCED = "announced"
WANTED = "wanted"
GRABBED = "grabbed"
IMPORTED = "imported"


def today_utc() -> date:
    return datetime.now(UTC).date()


def slot_state(
    release_date: str | None,
    confidence: str,
    *,
    today: date,
    imported: bool = False,
    grabbed: bool = False,
    wanted: bool = False,
) -> str:
    """Where one slot is on its way from announced to imported."""

    if imported:
        return IMPORTED
    if grabbed:
        return GRABBED
    if release_date and release_date > today.isoformat():
        return ANNOUNCED
    if wanted:
        return WANTED
    if release_date or confidence == RELEASED:
        return RELEASED
    return UNKNOWN


def _slots_from_works(works: list[dict[str, Any]]) -> dict[tuple, dict[str, Any]]:
    slots: dict[tuple, dict[str, Any]] = {}
    for work in works:
        number = canonical_label(work["number"])
        if number is None:
            continue
        key = (work["unit"], number, work["language"], work["edition"])
        slot = slots.setdefault(
            key,
            {"release_date": None, "date_source": work["source"]},
        )
        # Print and digital, or a reissue: the book is out from the first day
        # any of them is on sale.
        dates = [
            value for value in (slot["release_date"], work["release_date"]) if value
        ]
        slot["release_date"] = min(dates, default=None)
        slot["confidence"] = EXACT if dates else UNKNOWN
    # A work of one book is listed as number 0.
    for unit, number, language, edition in list(slots):
        if (unit, number, edition) == ("volume", "0", "single") and sum(
            key[0] == unit and key[2:] == (language, edition) for key in slots
        ) == 1:
            slots[(unit, "1", language, edition)] = slots.pop(
                (unit, number, language, edition)
            )
    return slots


def _slots_from_tracker(metadata: dict[str, Any]) -> dict[tuple, dict[str, Any]]:
    """What the publisher's own page shows as readable, without any date."""

    tracker = metadata.get("official_tracker") or {}
    if not tracker:
        return {}
    language = str(tracker.get("language") or "en").strip().casefold()
    source = str(tracker.get("source") or "viz")
    released = {
        "release_date": None,
        "date_source": source,
        "confidence": RELEASED,
    }
    slots = {
        ("volume", str(number), language, "single"): dict(released)
        for number in range(1, int(tracker.get("volume_count") or 0) + 1)
    }
    for raw in metadata.get("official_uncollected_chapters") or ():
        if label := canonical_label(raw):
            slots[("chapter", label, language, "single")] = dict(released)
    return slots


def sync_slots(
    database: Database, manga_id: str, metadata: dict[str, Any] | None = None
) -> None:
    """Bring the slots in line with the stored editions and the tracker."""

    if metadata is None:
        metadata = (database.get_series_metadata(manga_id) or {}).get("data") or {}
    slots = {
        **_slots_from_tracker(metadata),
        **_slots_from_works(list_works(database, manga_id)),
    }
    now = datetime.now(UTC).isoformat()
    with database.connect() as connection:
        stored = {
            (row["unit"], row["number"], row["language"], row["edition"]): (
                row["release_date"],
                row["date_source"],
                row["confidence"],
            )
            for row in connection.execute(
                "SELECT * FROM release_slot WHERE manga_id=?", (manga_id,)
            )
        }
        connection.executemany(
            "DELETE FROM release_slot WHERE manga_id=? AND unit=? AND number=? "
            "AND language=? AND edition=?",
            [(manga_id, *key) for key in stored.keys() - slots.keys()],
        )
        connection.executemany(
            """
            INSERT INTO release_slot (
                manga_id, unit, number, language, edition, release_date,
                date_source, confidence, first_seen_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(manga_id, unit, number, language, edition) DO UPDATE SET
                release_date=excluded.release_date,
                date_source=excluded.date_source,
                confidence=excluded.confidence,
                updated_at=excluded.updated_at
            """,
            [
                (manga_id, *key, *values, now, now)
                for key, slot in slots.items()
                if stored.get(key)
                != (
                    values := (
                        slot["release_date"],
                        slot["date_source"],
                        slot["confidence"],
                    )
                )
            ],
        )


def list_slots(database: Database, manga_id: str) -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            "SELECT * FROM release_slot WHERE manga_id=? "
            "ORDER BY language, edition, unit, CAST(number AS REAL), number",
            (manga_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def volume_releases(
    slots: list[dict[str, Any]], language: str, today: date
) -> dict[str, Any] | None:
    """The managed edition's volumes: which are out, and when the rest comes.

    ``None`` without a dated volume in this language: then nothing is known
    about its publication, and the catalogue's count stays the only guide.
    """

    volumes = [
        slot
        for slot in slots
        if slot["unit"] == "volume"
        and slot["edition"] == "single"
        and slot["language"] == language
        and slot["number"].isdecimal()
    ]
    if not any(slot["date_source"] == SOURCE for slot in volumes):
        return None
    limit = today.isoformat()
    released = [
        int(slot["number"])
        for slot in volumes
        if slot["confidence"] == RELEASED
        or (slot["release_date"] and slot["release_date"] <= limit)
    ]
    return {
        "language": language,
        "released_through": max(released, default=0),
        "announced": {
            slot["number"]: slot["release_date"]
            for slot in volumes
            if slot["release_date"] and slot["release_date"] > limit
        },
        "dates": {
            slot["number"]: slot["release_date"]
            for slot in volumes
            if slot["release_date"] and slot["release_date"] <= limit
        },
    }


def newly_released(
    before: dict[str, Any] | None, after: dict[str, Any] | None
) -> list[str]:
    """The volumes that came out between two states of the same edition.

    A series listed for the first time, or one that changed language, has no
    earlier state: its books are not news.
    """

    if not before or not after or before.get("language") != after.get("language"):
        return []
    return [
        str(number)
        for number in range(
            int(before.get("released_through") or 0) + 1,
            int(after.get("released_through") or 0) + 1,
        )
    ]


def refresh_volume_releases(
    database: Database, today: date | None = None, manga_id: str | None = None
) -> dict[str, list[str]]:
    """Copy due dates into the metadata.

    Returns the series whose copy changed, each with the volumes that came out.

    Cheap enough for every cycle: one read, and a write only when a date was
    added, moved or arrived, or when the series changed language.
    """

    today = today or today_utc()
    changed: dict[str, list[str]] = {}
    clause, values = ("WHERE m.id=?", (manga_id,)) if manga_id else ("", ())
    with database.connect() as connection:
        slots: dict[str, list[dict[str, Any]]] = {}
        for row in connection.execute(
            "SELECT s.* FROM release_slot s JOIN manga m ON m.id=s.manga_id " + clause,
            values,
        ):
            slots.setdefault(row["manga_id"], []).append(dict(row))
        for row in connection.execute(
            "SELECT m.id, m.preferred_language, "
            "json_extract(d.data_json, '$.volume_releases') AS current "
            "FROM manga m JOIN series_metadata d ON d.manga_id=m.id " + clause,
            values,
        ).fetchall():
            current = json.loads(row["current"]) if row["current"] else None
            wanted = volume_releases(
                slots.get(row["id"], []), str(row["preferred_language"]), today
            )
            if current == wanted:
                continue
            connection.execute(
                "UPDATE series_metadata SET data_json="
                "json_set(data_json, '$.volume_releases', json(?)) WHERE manga_id=?",
                (json.dumps(wanted), row["id"]),
            )
            changed[row["id"]] = newly_released(current, wanted)
    return changed


class VolumeGate:
    """Which books of a series can be wanted, from its publication dates."""

    def __init__(self, manga: dict[str, Any], metadata: dict[str, Any] | None):
        from tankarr.catalogue_consensus import managed_volume_count

        data = (metadata or {}).get("volume_releases") or {}
        language = str(manga.get("preferred_language") or "").strip().casefold()
        self.known = bool(data) and data.get("language") == language
        self.announced: dict[str, str] = (
            dict(data.get("announced") or {}) if self.known else {}
        )
        self.dates: dict[str, str] = dict(data.get("dates") or {}) if self.known else {}
        self.listed_through = (
            int(data.get("released_through") or 0) if self.known else 0
        )
        # The publisher's note "34 volumes (complete)" proves more books than a
        # list that lacks some of them.
        self.released_through = (
            max(self.listed_through, managed_volume_count(metadata, language) or 0)
            if self.known
            else None
        )

    def release_date(self, volume: object) -> str | None:
        label = str(volume)
        return self.announced.get(label) or self.dates.get(label)

    def is_announced(self, volume: object) -> bool:
        return str(volume) in self.announced

    def withheld(self, volume: object, *, offered: bool = False) -> bool:
        """Not out yet in the managed language, as far as anyone published.

        A book past the publisher's list is still wanted when a source already
        offers it in this language; one with a coming date is not.
        """

        if not self.known:
            return False
        if self.is_announced(volume):
            return True
        text = str(volume)
        return (
            text.isdecimal() and int(text) > (self.released_through or 0)
        ) and not offered
