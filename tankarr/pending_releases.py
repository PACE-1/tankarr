"""Releases that wait a while in case a better one is posted.

With a delay for its protocol, a release found by an automatic search is not
grabbed until it has been out for that long. When the first of the waiting
releases of a book or chapter is due, the best of them all is taken. What
waits is stored, so a restart changes nothing, and a person can take or drop
any of them. Without a delay nothing passes through here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from tankarr.chapter_mapping import canonical_number
from tankarr.database import Database, utc_now
from tankarr.redaction import redact_secrets
from tankarr.release_decision import TitleRules, decide_for_series
from tankarr.series_summary import automatic_updates_paused
from tankarr.service import RecoveryBlocked

if TYPE_CHECKING:
    from tankarr.monitor import ReleaseMonitor
    from tankarr.torrents import TorrentManager

logger = logging.getLogger(__name__)

CHECK_SECONDS = 60.0
#: How long a release dropped by hand stays refused.
DROPPED_DAYS = 180


async def grab_or_wait(
    torrents: Any,
    manga_id: str,
    release: dict[str, Any],
    *,
    volumes: Iterable[int] = (),
    chapter: str | None = None,
) -> dict[str, Any] | None:
    """Grab a release an automatic search chose, or ``None`` when it waits."""

    pending: PendingReleases | None = getattr(torrents, "pending", None)
    if pending is not None and await pending.holds(
        manga_id, release, volumes=volumes, chapter=chapter
    ):
        return None
    return await torrents.grab(manga_id, str(release["provider"]), str(release["id"]))


class PendingReleases:
    def __init__(
        self, database: Database, monitor: ReleaseMonitor, torrents: TorrentManager
    ):
        self.database = database
        self.monitor = monitor
        self.torrents = torrents
        self.task: asyncio.Task | None = None

    async def start(self) -> None:
        if self.monitor.settings.monitor_enabled and self.task is None:
            self.task = asyncio.create_task(self._run(), name="tankarr-pending")

    async def stop(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            try:
                await self.run_once()
            except RecoveryBlocked:
                pass  # nothing may be written now; the releases keep waiting
            except Exception:  # noqa: BLE001 - one bad pass must not end the task
                logger.exception("Could not settle the waiting releases")
            await asyncio.sleep(CHECK_SECONDS)

    def due_at(self, release: dict[str, Any]) -> datetime:
        """When the delay of its protocol is over, counted from its posting."""

        settings = self.monitor.settings
        minutes = {
            "usenet": settings.usenet_delay_minutes,
            "torrent": settings.torrent_delay_minutes,
        }.get(str(release.get("protocol") or "torrent"), 0)
        posted = found = _moment(release.get("found_at")) or datetime.now(UTC)
        if published := _moment(release.get("publish_at")):
            posted = min(published, found)
        return posted + timedelta(minutes=minutes)

    async def holds(
        self,
        manga_id: str,
        release: dict[str, Any],
        *,
        volumes: Iterable[int],
        chapter: str | None,
    ) -> bool:
        """Whether this release is not to be grabbed by the caller now."""

        if self._dropped(manga_id, release):
            return True
        waiting = self._rows(manga_id)
        due = self.due_at(release) <= datetime.now(UTC)
        if due and not waiting:
            return False
        self._add(manga_id, release, sorted(volumes), chapter)
        if due:
            # Something was waiting for exactly this moment: the best is taken.
            await self._settle(manga_id)
        return True

    async def run_once(self) -> None:
        now = datetime.now(UTC)
        due = {
            row["manga_id"]
            for row in self._rows()
            if self.due_at(row["release"]) <= now
            and row["manga_id"] not in self.monitor.hunting
        }
        for manga_id in sorted(due):
            await self._settle(manga_id)

    async def _settle(self, manga_id: str) -> None:
        """Take the best release of every slot that has waited long enough."""

        self.monitor.service.assert_mutations_allowed()
        series = await asyncio.to_thread(self.monitor.series_wanted, manga_id)
        waiting = self._rows(manga_id)
        volumes, chapters = await asyncio.to_thread(self._open, manga_id, waiting)
        series = replace(
            series,
            volumes=series.volumes | volumes,
            chapters=series.chapters | chapters,
        )
        rules = TitleRules.from_settings(self.monitor.settings, series.profile)
        while waiting:
            now = datetime.now(UTC)
            releases = self.torrents.prepare(
                manga_id, [rules.apply(row["release"]) for row in waiting]
            )
            choices = []
            for row, release in zip(waiting, releases, strict=True):
                decision, books, chapter = decide_for_series(
                    # Its family was judged when it was found.
                    release,
                    series,
                    corroborated=frozenset(series.titles),
                )
                if not decision.accepted or rules.refusal(release):
                    self._delete(row["id"])  # filled meanwhile, or not wanted
                    continue
                slots = {chapter} if chapter else set(books)
                choices.append((decision.score, slots, row, release, books, chapter))
            due = next(
                (item for item in choices if self.due_at(item[2]["release"]) <= now),
                None,
            )
            if due is None:
                return
            rivals = [item for item in choices if item[1] & due[1]]
            _score, _slots, row, release, books, chapter = max(
                rivals, key=lambda item: item[0]
            )
            self._delete(row["id"])
            waiting = [item[2] for item in choices if item[2]["id"] != row["id"]]
            try:
                await self._grab(manga_id, release, books, chapter)
            except Exception as exc:  # noqa: BLE001 - the next best one may work
                logger.warning(
                    "Waiting release %s not grabbed: %s",
                    release["title"],
                    redact_secrets(f"{type(exc).__name__}: {exc}")[:200],
                )
                continue
            series = replace(
                series,
                volumes=series.volumes - set(books),
                chapters=series.chapters - {chapter},
            )

    def _open(
        self, manga_id: str, waiting: list[dict[str, Any]]
    ) -> tuple[frozenset[int], frozenset[str]]:
        """What the waiting releases were found for and nothing has filled.

        A search can ask for a book that the Wanted list does not name: the
        one that holds a missing chapter.
        """

        manga = self.database.get_manga(manga_id)
        if not manga.get("monitored") or automatic_updates_paused(manga):
            return frozenset(), frozenset()
        owned = [
            row
            for row in self.database.list_chapters(
                manga_id, str(manga["preferred_language"])
            )
            if row["downloaded"]
        ]
        books = {
            canonical_number(row["volume"])
            for row in owned
            if row.get("release_unit") == "volume"
        } | {
            str(number)
            for number in self.database.pending_book_volumes([manga_id]).get(
                manga_id, set()
            )
        }
        numbers = {
            canonical_number(row["chapter"]) for row in owned if row["chapter"]
        } | self.database.pending_chapters(manga_id)
        return (
            frozenset(
                volume
                for row in waiting
                for volume in row["volumes"]
                if str(volume) not in books
            ),
            frozenset(
                row["chapter"]
                for row in waiting
                if row["chapter"] and canonical_number(row["chapter"]) not in numbers
            ),
        )

    async def _grab(
        self,
        manga_id: str,
        release: dict[str, Any],
        volumes: Iterable[int],
        chapter: str | None,
    ) -> dict[str, Any]:
        job = await self.torrents.grab(
            manga_id, str(release["provider"]), str(release["id"])
        )
        books = list(volumes)
        if chapter:
            self.database.update_torrent_download(job["id"], chapter_hint=chapter)
        elif len(books) == 1:
            self.database.update_torrent_download(job["id"], volume_hint=str(books[0]))
        return job

    # -- by hand ---------------------------------------------------------

    def listing(self) -> list[dict[str, Any]]:
        """What waits, without the reference that downloads it."""

        titles = {str(item["id"]): item["title"] for item in self.database.list_manga()}
        rows = [
            {
                "id": row["id"],
                "manga_id": row["manga_id"],
                "manga_title": titles.get(row["manga_id"], ""),
                "title": str(row["release"]["title"]),
                "indexer": str(row["release"].get("indexer") or ""),
                "protocol": str(row["release"].get("protocol") or "torrent"),
                "volumes": row["volumes"],
                "chapter": row["chapter"],
                "due_at": self.due_at(row["release"]).isoformat(),
            }
            for row in self._rows()
        ]
        return sorted(rows, key=lambda row: row["due_at"])

    async def grab_now(self, pending_id: int) -> dict[str, Any]:
        row = self._row(pending_id)
        self.monitor.service.assert_mutations_allowed()
        (release,) = self.torrents.prepare(row["manga_id"], [row["release"]])
        job = await self._grab(row["manga_id"], release, row["volumes"], row["chapter"])
        self._delete(pending_id)
        return job

    def drop(self, pending_id: int) -> None:
        """Do not take this release, and do not let a search bring it back."""

        self.monitor.service.assert_mutations_allowed()
        self._row(pending_id)
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE pending_release SET dropped_at=? WHERE id=?",
                (utc_now(), pending_id),
            )

    # -- storage ---------------------------------------------------------

    def _rows(self, manga_id: str | None = None) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM pending_release WHERE dropped_at IS NULL "
                "AND manga_id=COALESCE(?, manga_id) ORDER BY id",
                (manga_id,),
            ).fetchall()
        return [_decode(row) for row in rows]

    def _row(self, pending_id: int) -> dict[str, Any]:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM pending_release WHERE id=? AND dropped_at IS NULL",
                (pending_id,),
            ).fetchone()
        if row is None:
            raise KeyError(pending_id)
        return _decode(row)

    def _dropped(self, manga_id: str, release: dict[str, Any]) -> bool:
        since = datetime.now(UTC) - timedelta(days=DROPPED_DAYS)
        with self.database.connect() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM pending_release WHERE manga_id=? AND info_hash=? "
                    "AND dropped_at > ?",
                    (manga_id, str(release["info_hash"]), since.isoformat()),
                ).fetchone()
                is not None
            )

    def _add(
        self,
        manga_id: str,
        release: dict[str, Any],
        volumes: list[int],
        chapter: str | None,
    ) -> None:
        stored = {
            **{key: value for key, value in release.items() if key[0] != "_"},
            "found_at": utc_now(),
        }
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO pending_release "
                "(manga_id, info_hash, volumes_json, chapter, release_json) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(manga_id, info_hash) DO UPDATE "
                # Seen again: the reference that downloads it may be a new one.
                "SET volumes_json=excluded.volumes_json, chapter=excluded.chapter, "
                "release_json=json_set(excluded.release_json, '$.found_at', "
                "json_extract(release_json, '$.found_at')), dropped_at=NULL",
                (
                    manga_id,
                    str(release["info_hash"]),
                    json.dumps(volumes),
                    chapter,
                    json.dumps(stored, ensure_ascii=False, default=str),
                ),
            )

    def _delete(self, pending_id: int) -> None:
        with self.database.connect() as connection:
            connection.execute("DELETE FROM pending_release WHERE id=?", (pending_id,))


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "manga_id": str(row["manga_id"]),
        "volumes": json.loads(row["volumes_json"]),
        "chapter": row["chapter"],
        "release": json.loads(row["release_json"]),
    }


def _moment(value: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


__all__ = ["PendingReleases", "grab_or_wait"]
