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
from tankarr.error_text import failure_text
from tankarr.failures import LOCAL, SERVICE
from tankarr.monitoring import BACKLOG_MONITOR_MODES
from tankarr.redaction import redact_secrets
from tankarr.release_decision import (
    SeriesWanted,
    TitleRules,
    decide_for_series,
)
from tankarr.series_summary import automatic_updates_paused
from tankarr.service import RecoveryBlocked

if TYPE_CHECKING:
    from tankarr.monitor import ReleaseMonitor
    from tankarr.torrents import TorrentManager

logger = logging.getLogger(__name__)

CHECK_SECONDS = 60.0
#: How long a release dropped by hand stays refused.
DROPPED_DAYS = 180


class SlotFilled(ValueError):
    """The book or chapter was taken after the release was chosen for it."""


async def grab_or_wait(
    torrents: Any,
    manga_id: str,
    release: dict[str, Any],
    *,
    volumes: Iterable[int] = (),
    chapter: str | None = None,
    only_wanted: bool = False,
    by_hand: bool = False,
) -> dict[str, Any] | None:
    """Grab a release an automatic search chose, or ``None`` when it waits.

    Raises ``SlotFilled`` when something else brings the book in meanwhile, or
    when its monitoring was turned off, it was set to Ignored or the series was
    removed while the search ran. A person can search for what is not monitored
    too: that is ``by_hand``. ``only_wanted`` also refuses
    what Wanted has stopped asking for; a search does not set it, because it
    can ask for books that Wanted leaves out.
    """

    pending: PendingReleases | None = getattr(torrents, "pending", None)
    if pending is not None:
        return await pending.take(
            manga_id,
            release,
            volumes=volumes,
            chapter=chapter,
            only_wanted=only_wanted,
            by_hand=by_hand,
        )
    return await torrents.grab(manga_id, str(release["provider"]), str(release["id"]))


class PendingReleases:
    def __init__(
        self, database: Database, monitor: ReleaseMonitor, torrents: TorrentManager
    ):
        self.database = database
        self.monitor = monitor
        self.torrents = torrents
        self.task: asyncio.Task | None = None
        self._series_locks: dict[str, asyncio.Lock] = {}

    def series_lock(self, manga_id: str) -> asyncio.Lock:
        """Held from "is this still missing?" to the job that takes the slot.

        No other lock is taken under it and no request is made: the release is
        handed to its client after it.
        """

        return self._series_locks.setdefault(manga_id, asyncio.Lock())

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

    async def take(
        self,
        manga_id: str,
        release: dict[str, Any],
        *,
        volumes: Iterable[int],
        chapter: str | None,
        only_wanted: bool,
        by_hand: bool = False,
    ) -> dict[str, Any] | None:
        """Grab this release, or store it and return ``None``."""

        books = sorted(volumes)
        async with self.series_lock(manga_id):
            # The caller judged it before other work, maybe minutes ago.
            if not by_hand and (
                stopped := await asyncio.to_thread(
                    self._stopped, manga_id, books, chapter
                )
            ):
                raise SlotFilled(stopped)
            if await asyncio.to_thread(self._filled, manga_id, books, chapter):
                raise SlotFilled("already in the library or on its way")
            if not by_hand and self._ignored(manga_id).intersection(map(str, books)):
                raise SlotFilled("set to Ignored")
            # A search by hand is the operator's choice: it does not wait.
            due = by_hand or self.due_at(release) <= datetime.now(UTC)
            waits = not by_hand and (
                not due
                or any(
                    chapter == row["chapter"]
                    if chapter
                    else not set(books).isdisjoint(row["volumes"])
                    for row in self._rows(manga_id)
                )
            )
            if not waits and only_wanted:
                series = await asyncio.to_thread(self._wanted, manga_id, books)
                if chapter not in {None, *series.chapters} or not (
                    series.volumes.issuperset(books)
                ):
                    raise SlotFilled("no longer wanted")
            if str(release["info_hash"]) in self.dropped(manga_id):
                raise SlotFilled("dropped from the waiting releases")
            if waits:
                self._add(manga_id, release, books, chapter)
            else:
                job, fresh = self._reserve(manga_id, release, books, chapter)
        if waits:
            if due:
                # Something waited for exactly this moment: the best is taken.
                await self._settle(manga_id)
            return None
        if fresh is None:
            return job
        try:
            return await self.torrents.hand_over(job, fresh)
        except Exception as exc:
            job = self.database.get_torrent_download(job["id"])
            if not only_wanted or job["failure_scope"] not in {LOCAL, SERVICE}:
                raise
            # A feed shows a release once, and its client is down just now: it
            # waits until a failed download may be tried again.
            _log_failure(release, exc)
            self._add(manga_id, release, books, chapter)
            return None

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

        while (taken := await self._take_next(manga_id)) is not None:
            job, release, row = taken
            try:
                await self.torrents.hand_over(job, release)
            except Exception as exc:  # noqa: BLE001 - the next best one may work
                _log_failure(release, exc)
                job = self.database.get_torrent_download(job["id"])
                if job["failure_scope"] in {LOCAL, SERVICE}:
                    # The others would meet the same client. This one waits on
                    # until a failed download may be tried again.
                    self._restore(row)
                    return

    async def _take_next(
        self, manga_id: str
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
        """Reserve the best release of one slot that is due, if there is any."""

        async with self.series_lock(manga_id):
            self.monitor.service.assert_mutations_allowed()
            found = {book for row in self._rows(manga_id) for book in row["volumes"]}
            series = await asyncio.to_thread(self._wanted, manga_id, found)
            rules = TitleRules.from_settings(self.monitor.settings, series.profile)
            waiting = self._rows(manga_id)
            now = datetime.now(UTC)
            releases = self.torrents.prepare(
                manga_id, [rules.apply(row["release"]) for row in waiting]
            )
            choices = []
            for row, release in zip(waiting, releases, strict=True):
                download = release["download"] or {}
                if download.get("given_up"):
                    # Its client failed every time: no automatic retry will
                    # come, so it would wait here for good. The failed
                    # download keeps the error and the Retry button.
                    self._delete(row["id"])
                    self.database.update_torrent_download(
                        int(download["id"]),
                        message=(
                            f"{download.get('message') or 'Download failed'}"
                            " · no longer waiting: use Retry to try it again"
                        )[:300],
                    )
                    logger.warning(
                        "Gave up a waiting release after repeated failures: %s",
                        redact_secrets(str(row["release"].get("title") or "")),
                    )
                    continue
                # Its client was away, and it is too early to try again.
                resting = download.get("retryable") is False
                if resting:
                    release["download"] = None
                decision, books, chapter = decide_for_series(
                    # Its family was judged when it was found, and its date.
                    release,
                    series,
                    corroborated=frozenset(series.titles),
                    clues=series.clues([]),
                )
                if not decision.accepted or rules.refusal(release):
                    self._delete(row["id"])  # filled meanwhile, or not wanted
                    continue
                if resting:
                    continue
                slots = {chapter} if chapter else set(books)
                choices.append((decision.score, slots, row, release, books, chapter))
            while due := next(
                (item for item in choices if self.due_at(item[2]["release"]) <= now),
                None,
            ):
                best = max(
                    (item for item in choices if item[1] & due[1]),
                    key=lambda item: item[0],
                )
                choices.remove(best)
                _score, _slots, row, release, books, chapter = best
                try:
                    job, fresh = self._reserve(manga_id, release, books, chapter)
                except RecoveryBlocked:
                    raise
                except Exception as exc:  # noqa: BLE001 - the next best one may work
                    self._delete(row["id"])
                    _log_failure(release, exc)
                    continue
                self._delete(row["id"])
                if fresh is not None:
                    return job, fresh, row
            return None

    def _wanted(self, manga_id: str, found: Iterable[int]) -> SeriesWanted:
        """What the series is missing now, as a waiting release is judged.

        A search can ask for a book that ``series_wanted`` leaves out: one that
        holds a missing chapter, one held only as chapters, or one of which
        every source release was refused. Of the books in ``found``, these
        count for as long as their reason does.
        """

        from tankarr.monitor import books_held_as_chapters

        manga = self.database.get_manga(manga_id)
        entry = next(
            (
                item
                for item in self.monitor.service.list_wanted()
                if str(item["manga"]["id"]) == manga_id
            ),
            {"manga": manga, "chapters": []},
        )
        series = self.monitor.series_wanted(manga_id, entry)
        books = set(series.volumes)
        others = set(found) - books
        if others and manga.get("monitored") and not automatic_updates_paused(manga):
            rows = [{**row, "blocked": False} for row in entry["chapters"]]
            reasons = set(
                self.monitor._missing_books(
                    {**entry, "chapters": rows}, manga, chapter_fallback=True
                )[0]
            )
            if self.monitor.settings.book_upgrade_enabled:
                reasons.update(
                    books_held_as_chapters(
                        self.database,
                        self.monitor.settings,
                        self.monitor.service,
                        manga_id,
                    )
                )
            books |= others & reasons
        ignored = self._ignored(manga_id)
        return replace(
            series,
            volumes=frozenset(book for book in books if str(book) not in ignored),
        )

    def _stopped(
        self, manga_id: str, books: list[int], chapter: str | None
    ) -> str | None:
        """Why nothing may be grabbed for these any more, or ``None``."""

        try:
            manga = self.database.get_manga(manga_id)
        except KeyError:
            return "the series was removed"
        if chapter is not None:
            wanted = self.monitor.service.list_wanted()
            still = any(
                chapter == row.get("chapter")
                or canonical_number(chapter)
                == (canonical_number(row.get("chapter")) or "")
                for entry in wanted
                if str(entry["manga"]["id"]) == manga_id
                for row in entry["chapters"]
            )
        else:
            # A book of a monitored series can hold what Wanted lists as
            # chapters. Otherwise only the books followed one by one count.
            still = manga["monitor_mode"] in BACKLOG_MONITOR_MODES or not (
                self._wanted(manga_id, books).volumes.isdisjoint(books)
            )
        return None if still else "no longer monitored"

    def _ignored(self, manga_id: str) -> set[str]:
        return {
            str(item["volume_key"])
            for item in self.database.list_volume_monitor_overrides(manga_id)
            if item.get("state") == "ignored"
        }

    def _filled(self, manga_id: str, books: list[int], chapter: str | None) -> bool:
        """Whether one of these is in the library or being brought in."""

        from tankarr.monitor import books_in_progress

        current = self.database.preferred_missing_releases(manga_id)
        owned = [
            row
            for row in self.database.list_chapters(
                manga_id, str(self.database.get_manga(manga_id)["preferred_language"])
            )
            if row["downloaded"]
        ]
        if chapter is not None:
            number = canonical_number(chapter)
            if number is None:
                return False
            busy = self.database.pending_chapters(manga_id) | {
                canonical_number(row["chapter"])
                for row in current
                if row.get("chapter") and row.get("queue_status")
            }
            if number in busy:
                return True
            return number in {canonical_number(row["chapter"]) for row in owned} and (
                chapter not in self._wanted(manga_id, ()).chapters
            )
        numbers = {str(book) for book in books}
        if numbers & books_in_progress(
            self.database, self.monitor.settings, manga_id, current
        ):
            return True
        held = {
            book
            for book in books
            if str(book)
            in {
                canonical_number(row["volume"])
                for row in owned
                if row.get("release_unit") == "volume"
            }
        }
        # Wanted can ask for an owned book: one built by hand, to be replaced.
        return bool(held and not held <= self._wanted(manga_id, held).volumes)

    def _reserve(
        self,
        manga_id: str,
        release: dict[str, Any],
        books: Iterable[int],
        chapter: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        books = list(books)
        return self.torrents.reserve(
            manga_id,
            str(release["provider"]),
            str(release["id"]),
            volume=books[0] if len(books) == 1 else None,
            chapter=chapter,
        )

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
        manga_id = self._row(pending_id)["manga_id"]
        self.monitor.service.assert_mutations_allowed()
        async with self.series_lock(manga_id):
            row = self._row(pending_id)
            slot = (row["volumes"], row["chapter"])
            if await asyncio.to_thread(self._filled, manga_id, *slot):
                raise SlotFilled("This is already in the library or on its way")
            self._row(pending_id)  # not dropped meanwhile
            (release,) = self.torrents.prepare(manga_id, [row["release"]])
            job, fresh = self._reserve(manga_id, release, *slot)
        if fresh is not None:
            job = await self.torrents.hand_over(job, fresh)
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

    def dropped(self, manga_id: str) -> frozenset[str]:
        """The releases that a person dropped, by hash."""

        since = datetime.now(UTC) - timedelta(days=DROPPED_DAYS)
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT info_hash FROM pending_release WHERE manga_id=? "
                "AND dropped_at > ?",
                (manga_id, since.isoformat()),
            ).fetchall()
        return frozenset(str(row["info_hash"]) for row in rows)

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

    def _restore(self, row: dict[str, Any]) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO pending_release "
                "(id, manga_id, info_hash, volumes_json, chapter, release_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    row["manga_id"],
                    str(row["release"]["info_hash"]),
                    json.dumps(row["volumes"]),
                    row["chapter"],
                    json.dumps(row["release"], ensure_ascii=False, default=str),
                ),
            )

    def _delete(self, pending_id: int) -> None:
        with self.database.connect() as connection:
            connection.execute("DELETE FROM pending_release WHERE id=?", (pending_id,))


def _log_failure(release: dict[str, Any], exc: Exception) -> None:
    logger.warning(
        "Waiting release %s not grabbed: %s",
        release["title"],
        redact_secrets(failure_text(exc))[:200],
    )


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


__all__ = ["PendingReleases", "SlotFilled", "grab_or_wait"]
