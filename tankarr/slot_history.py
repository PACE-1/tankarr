"""What happened to each book and chapter, kept for good.

The recovery ledger holds only the latest answer of each channel, and a job
disappears with its download. This is the record behind both: which releases
were found or rejected for a slot, and what was grabbed, failed, imported or
replaced.

Grabs, failures and imports are written by database triggers. Downloads end in
many places, and a trigger is the one point that all of them pass.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from tankarr.chapter_mapping import canonical_number

if TYPE_CHECKING:
    from tankarr.database import Database

FOUND = "found"
REJECTED = "rejected"
#: What searches said is kept this long after it was last said.
JUDGEMENT_DAYS = 180

_PACK = re.compile(r"\s*(\d+)\s*[-~]\s*(\d+)\s*")

SLOT_EVENT_TABLE = """
CREATE TABLE IF NOT EXISTS slot_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    volume TEXT,
    chapter TEXT,
    event TEXT NOT NULL,
    release_title TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    -- Whose fault a failure was, as the job said at that moment.
    failure_scope TEXT NOT NULL DEFAULT '',
    torrent_id INTEGER,
    times INTEGER NOT NULL DEFAULT 1,
    at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_slot_event_manga ON slot_event(manga_id, id);

CREATE INDEX IF NOT EXISTS idx_slot_event_torrent ON slot_event(torrent_id);

-- A search repeats its answers; each is one row that says how often.
CREATE UNIQUE INDEX IF NOT EXISTS idx_slot_event_judgement ON slot_event(
    manga_id, COALESCE(volume, ''), COALESCE(chapter, ''), event, release_title, detail
) WHERE event IN ('found', 'rejected');
"""


def install_slot_history(connection: sqlite3.Connection, *, own: Iterable[str]) -> None:
    """Create the triggers. Files of the ``own`` providers were not acquired."""

    not_own = ",".join(f"'{provider}'" for provider in sorted(own))
    torrent = (
        "INSERT INTO slot_event (manga_id, volume, chapter, event, release_title, "
        "source, detail, failure_scope, torrent_id, at) "
        "VALUES (NEW.manga_id, NEW.volume_hint, "
        "NEW.chapter_hint, '{event}', NEW.title, COALESCE(NEW.indexer, NEW.source), "
        "{detail}, NEW.failure_scope, NEW.id, NEW.updated_at);"
    )
    job = (
        "INSERT INTO slot_event (manga_id, volume, chapter, event, release_title, "
        "source, detail, at) SELECT NEW.manga_id, volume, chapter, '{event}', title, "
        "provider, {detail}, NEW.updated_at FROM chapter_release "
        "WHERE id=NEW.chapter_id;"
    )
    # A second downloaded release of the slot, at the moment this one arrives,
    # is the copy it replaces.
    imported = (
        "INSERT INTO slot_event (manga_id, volume, chapter, event, release_title, "
        "source, at) VALUES (NEW.manga_id, NEW.volume, NEW.chapter, "
        "CASE WHEN EXISTS (SELECT 1 FROM chapter_release other "
        "WHERE other.manga_id=NEW.manga_id AND other.id<>NEW.id "
        "AND other.downloaded=1 AND other.language=NEW.language "
        "AND other.chapter IS NEW.chapter "
        "AND (NEW.chapter IS NOT NULL OR other.volume IS NEW.volume)) "
        "THEN 'upgraded' ELSE 'imported' END, "
        "NEW.title, NEW.provider, NEW.updated_at);"
    )
    replaced = (
        "INSERT INTO slot_event (manga_id, volume, chapter, event, release_title, "
        "source, at) VALUES (NEW.manga_id, NEW.volume, NEW.chapter, 'upgraded', "
        "COALESCE(json_extract(NEW.acquired_json, '$.title'), NEW.title), "
        "NEW.provider, NEW.updated_at);"
    )
    for name, timing, body in (
        (
            "slot_event_torrent_grabbed",
            "AFTER INSERT ON torrent_download",
            torrent.format(event="grabbed", detail="''"),
        ),
        (
            "slot_event_torrent_retried",
            "AFTER UPDATE OF status ON torrent_download WHEN OLD.status='failed' "
            "AND NEW.status IN ('adding','queued')",
            torrent.format(event="grabbed", detail="'tried again'"),
        ),
        (
            "slot_event_torrent_failed",
            "AFTER UPDATE OF status ON torrent_download WHEN NEW.status='failed' "
            "AND OLD.status<>'failed'",
            torrent.format(event="failed", detail="NEW.message"),
        ),
        (
            # The slot a grab is for is only known for certain after it.
            "slot_event_torrent_slot",
            "AFTER UPDATE OF volume_hint, chapter_hint ON torrent_download",
            "UPDATE slot_event SET volume=NEW.volume_hint, chapter=NEW.chapter_hint "
            "WHERE torrent_id=NEW.id;",
        ),
        (
            "slot_event_job_grabbed",
            "AFTER INSERT ON download_job",
            job.format(event="grabbed", detail="''"),
        ),
        (
            "slot_event_job_failed",
            "AFTER UPDATE OF status ON download_job WHEN NEW.status='failed' "
            "AND OLD.status<>'failed'",
            job.format(event="failed", detail="NEW.message"),
        ),
        (
            "slot_event_inserted",
            "AFTER INSERT ON chapter_release WHEN NEW.downloaded=1 "
            f"AND NEW.provider NOT IN ({not_own})",
            imported,
        ),
        (
            "slot_event_imported",
            "AFTER UPDATE OF downloaded ON chapter_release WHEN NEW.downloaded=1 "
            f"AND OLD.downloaded=0 AND NEW.provider NOT IN ({not_own})",
            imported,
        ),
        (
            # The release is recorded last, when the new file is in its place.
            "slot_event_replaced",
            "AFTER UPDATE OF acquired_json ON chapter_release WHEN NEW.downloaded=1 "
            "AND OLD.downloaded=1 AND OLD.acquired_json<>NEW.acquired_json "
            f"AND NEW.provider NOT IN ({not_own})",
            replaced,
        ),
    ):
        connection.execute(
            f"CREATE TRIGGER IF NOT EXISTS {name} {timing} BEGIN {body} END"
        )


def record_judgements(
    database: Database, manga_id: str, rows: Iterable[dict[str, Any]]
) -> None:
    """Remember what a search made of the releases it saw for each slot."""

    now = datetime.now(UTC)
    with database.connect() as connection:
        if not connection.execute(
            "SELECT 1 FROM manga WHERE id=?", (manga_id,)
        ).fetchone():
            return  # deleted while the search was running
        connection.executemany(
            "INSERT INTO slot_event (manga_id, volume, chapter, event, "
            "release_title, source, detail, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(manga_id, COALESCE(volume, ''), COALESCE(chapter, ''), "
            "event, release_title, detail) WHERE event IN ('found', 'rejected') "
            "DO UPDATE SET times=times+1, at=excluded.at",
            [
                (
                    manga_id,
                    row["volume"],
                    row["chapter"],
                    FOUND if row["accepted"] else REJECTED,
                    str(row["title"])[:300],
                    str(row["source"])[:200],
                    "" if row["accepted"] else str(row["reason"])[:300],
                    now.isoformat(),
                )
                for row in rows
            ],
        )
        connection.execute(
            "DELETE FROM slot_event WHERE manga_id=? AND event IN (?, ?) AND at < ?",
            (
                manga_id,
                FOUND,
                REJECTED,
                (now - timedelta(days=JUDGEMENT_DAYS)).isoformat(),
            ),
        )


def hinted_volumes(hint: str | None) -> range | tuple[int, ...]:
    """The books a download's hint names: "7", or "1-14" for a pack."""

    if pack := _PACK.fullmatch(str(hint or "")):
        return range(int(pack.group(1)), int(pack.group(2)) + 1)
    number = canonical_number(hint)
    return (int(number),) if number is not None and number.isdigit() else ()


def _covers(row: sqlite3.Row, volume: str | None, chapter: str | None) -> bool:
    if chapter is not None:
        return canonical_number(row["chapter"]) == chapter
    if row["chapter"]:
        return False
    if canonical_number(row["volume"]) == volume:
        return True
    return str(volume).isdigit() and int(str(volume)) in hinted_volumes(row["volume"])


def latest_event(database: Database) -> int:
    with database.connect() as connection:
        row = connection.execute("SELECT MAX(id) FROM slot_event").fetchone()
    return int(row[0] or 0)


def release_failures(
    database: Database,
    *,
    after: int = 0,
    manga_id: str | None = None,
    since: datetime | None = None,
    volume: str | None = None,
    chapter: str | None = None,
) -> list[dict[str, Any]]:
    """Downloads that failed because of the release itself, oldest first.

    Leaves out faults of this host or a client, a download the operator
    removed, and a source file grabbed for translation.
    """

    with database.connect() as connection:
        rows = connection.execute(
            "SELECT event.id, event.manga_id, event.volume, event.chapter, "
            "event.release_title FROM slot_event event "
            "JOIN torrent_download job ON job.id=event.torrent_id "
            "WHERE event.event='failed' AND event.id > ? AND event.at >= ? "
            "AND event.manga_id = COALESCE(?, event.manga_id) "
            "AND event.failure_scope='' AND event.detail NOT LIKE ? "
            "AND json_extract(job.language_evidence_json, '$.translation_request') "
            "IS NULL ORDER BY event.id",
            (
                after,
                since.isoformat() if since else "",
                manga_id,
                # Removed by hand in qBittorrent or in SABnzbd: either way the
                # operator's choice, not a fault of the release.
                "Removed from % outside Tankarr%",
            ),
        ).fetchall()
    return [
        dict(row)
        for row in rows
        if (volume is None and chapter is None)
        or _covers(row, canonical_number(volume), canonical_number(chapter))
    ]


def slot_history(
    database: Database,
    manga_id: str,
    *,
    volume: str | None = None,
    chapter: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """The events of one book or chapter, newest first."""

    chapter = canonical_number(chapter)
    volume = canonical_number(volume) if chapter is None else None
    if chapter is None and volume is None:
        return []
    with database.connect() as connection:
        rows = connection.execute(
            "SELECT id, volume, chapter, event, release_title, source, detail, "
            "times, at FROM slot_event WHERE manga_id=? ORDER BY at DESC, id DESC",
            (manga_id,),
        ).fetchall()
    events = [dict(row) for row in rows if _covers(row, volume, chapter)]
    return events[:limit]


__all__ = [
    "SLOT_EVENT_TABLE",
    "hinted_volumes",
    "install_slot_history",
    "latest_event",
    "record_judgements",
    "release_failures",
    "slot_history",
]
