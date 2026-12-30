from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any

from tankarr.catalogue import NO_REMOTE_PROVIDERS
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.error_text import failure_text
from tankarr.monitor_schedule import (
    WEEKLY_SECONDS,
    effective_status,
    is_due,
    is_hot,
    parse_timestamp,
    series_interval_seconds,
    should_defer,
)
from tankarr.monitoring import (
    BACKLOG_MONITOR_MODES,
    FUTURE_MONITOR_MODES,
    normalize_monitor_mode,
    publication_completed,
)
from tankarr.search_memo import SearchMemo, current_memo, remembers_searches
from tankarr.series_summary import automatic_updates_paused
from tankarr.service import (
    PRIMARY_SOURCE_FAILURE_NOTE,
    RecoveryBlocked,
    TankarrService,
)
from tankarr.suwayomi_runtime import SuwayomiDeferred
from tankarr.worker import DownloadWorker

if TYPE_CHECKING:
    from tankarr.release_decision import SeriesWanted
    from tankarr.release_sources import ReleaseSourceManager
    from tankarr.release_upgrade import Held

logger = logging.getLogger(__name__)

WANTED_SEARCH_LAST_AT_SETTING = "__runtime_wanted_search_last_at"
WANTED_SEARCH_LAST_RESULT_SETTING = "__runtime_wanted_search_last_result"
# What the operator has already been told needs a decision.
DECISIONS_NOTIFIED_SETTING = "__runtime_decisions_notified"


def books_in_progress(
    database: Database, settings: Settings, manga_id: str, current: list[dict[str, Any]]
) -> set[str]:
    """Book numbers something is already bringing in, so no search is due.

    Only a live download occupies a slot: an imported book whose library
    file was deleted must be searched again. Pack hints occupy every volume
    they cover while the download is pending; a queued release occupies its
    volume; with automatic assembly on, a book whose chapter files are all
    ready will be assembled instead.
    """

    taken = {
        str(volume)
        for volume in database.pending_book_volumes([manga_id]).get(manga_id, set())
    }
    taken.update(
        str(int(str(row["volume"])))
        for row in current
        if row.get("queue_status") and str(row.get("volume") or "").isdigit()
    )
    if settings.assemble_books_automatically:
        from tankarr.series_units import load_series_units

        taken.update(
            str(int(str(group["volume"])))
            for group in load_series_units(database, manga_id)["books"]
            if group.get("can_assemble") and str(group.get("volume") or "").isdigit()
        )
    taken.update(
        str(release["volume"])
        for release in current
        if release.get("volume")
        and not release.get("chapter")
        and release.get("queue_status")
    )
    return taken


def books_held_as_chapters(
    database: Database, settings: Settings, service: TankarrService, manga_id: str
) -> list[int]:
    """The books of a series that the book upgrade may search for now."""

    books = service.chapter_covered_books(manga_id)
    if not books:
        return []
    # The same books the missing-volume hunt leaves alone: a live
    # download, a queued volume job, an automatic assembly. A book
    # the operator ignored is not wanted in any form.
    taken = books_in_progress(
        database, settings, manga_id, database.preferred_missing_releases(manga_id)
    )
    taken.update(
        str(item["volume_key"])
        for item in database.list_volume_monitor_overrides(manga_id)
        if item.get("state") == "ignored"
    )
    return [book for book in books if str(book) not in taken]


class ReleaseMonitor:
    """Periodically refresh monitored titles and safely queue only new releases."""

    # Indexer queries cost time and goodwill, so one pass probes at most this
    # many series for book offers; a longer Wanted list rotates across cycles.
    BOOK_PROBE_PER_CYCLE = 10

    def __init__(
        self,
        settings: Settings,
        database: Database,
        service: TankarrService,
        worker: DownloadWorker,
        release_sources: ReleaseSourceManager | None = None,
    ):
        self.settings = settings
        # What the series-level book hunt answered this pass, per series.
        self._last_book_hunt: dict[str, dict[str, Any]] = {}
        # Last book-upgrade search per series (monotonic seconds).
        self._book_upgrade_attempts: dict[str, float] = {}
        self._last_book_probe_id: str | None = None
        self.database = database
        self.service = service
        self.worker = worker
        self.release_sources = release_sources
        self.translations = None
        self.task: asyncio.Task | None = None
        # True only while a cycle is inside run_cycle, not while the task
        # sleeps until the next interval. Idle shutdown treats that as "the
        # next pass is now" so it does not stop the server mid-cycle.
        self.cycle_active = False
        # True only while this cycle is inside the Suwayomi refresh batch.
        # Catalogue cleanup waits for this, not for the whole cycle: the
        # batch is released before cleanup runs.
        self.suwayomi_batch_active = False
        # Set by the application once catalogue maintenance exists. Called
        # after the Suwayomi batch, with the batch flag already clear.
        self.after_suwayomi_batch: Callable[[], Any] | None = None
        # Called inside the Suwayomi hold, after the series refresh and before
        # the server is released. Metadata uses it to fetch covers that were
        # skipped while the server was down.
        self.during_suwayomi_hold: Callable[[], Any] | None = None
        # Last catalogue cleanup and compact, including a failure. The System
        # page turns an error here into an alert; the value is None until a
        # pass has run in this process.
        self.suwayomi_catalogue_status: dict[str, Any] | None = None
        # Managed Suwayomi: one hold for the series that need it, or for a
        # Wanted pass, so the server starts once per pass instead of once
        # per series.
        self.suwayomi_session: (
            Callable[[], AbstractAsyncContextManager[None]] | None
        ) = None
        self._wanted_scheduler_task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._wanted_search_lock = asyncio.Lock()
        # Series whose indexer search is under way: the feed leaves them to it.
        self.hunting: set[str] = set()
        self._unqueued_new: dict[str, list[str]] = {}
        self._wanted_search_task: asyncio.Task[dict[str, Any]] | None = None
        self.last_cycle_at: str | None = None
        self.last_cycle_error: str | None = None
        self.last_cycle_checked = 0
        self.last_cycle_deferred = 0
        self.last_wanted_search_at: str | None = None
        self.last_wanted_search_result: dict[str, Any] | None = None
        self.last_wanted_search_error: str | None = None
        self.wanted_started_at: str | None = None
        self.wanted_current_manga_id: str | None = None
        self.wanted_progress = {"processed": 0, "total": 0}
        self._restore_wanted_search_state()

    def _restore_wanted_search_state(self) -> None:
        """Keep a deploy from immediately repeating the last expensive pass."""
        try:
            stored = self.database.get_setting_overrides()
            last_at = str(stored.get(WANTED_SEARCH_LAST_AT_SETTING) or "")
            if last_at:
                parsed = datetime.fromisoformat(last_at)
                if parsed.tzinfo is not None:
                    self.last_wanted_search_at = last_at
            raw_result = stored.get(WANTED_SEARCH_LAST_RESULT_SETTING)
            result = json.loads(raw_result) if raw_result else None
            if isinstance(result, dict):
                self.last_wanted_search_result = result
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
            # Runtime telemetry must never make Tankarr fail to start.
            return

    def _persist_wanted_search_state(self) -> None:
        try:
            if self.last_wanted_search_at:
                self.database.save_setting(
                    WANTED_SEARCH_LAST_AT_SETTING,
                    self.last_wanted_search_at,
                )
            if self.last_wanted_search_result is not None:
                self.database.save_setting(
                    WANTED_SEARCH_LAST_RESULT_SETTING,
                    json.dumps(
                        self.last_wanted_search_result,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
        except (AttributeError, OSError, TypeError, ValueError):
            # A later cycle can retry persistence; recovery itself succeeded.
            return

    async def start(self) -> None:
        if not self.settings.monitor_enabled or self.task is not None:
            return
        self._stop.clear()
        self.task = asyncio.create_task(self._run(), name="tankarr-release-monitor")
        self._wanted_scheduler_task = asyncio.create_task(
            self._run_wanted(), name="tankarr-wanted-scheduler"
        )

    async def stop(self) -> None:
        self._stop.set()
        tasks = {
            task
            for task in (
                self.task,
                self._wanted_scheduler_task,
                self._wanted_search_task,
            )
            if task is not None
        }
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.task = None
        self._wanted_scheduler_task = None
        self._wanted_search_task = None
        self.wanted_current_manga_id = None

    async def _run(self) -> None:
        while True:
            try:
                await self.run_cycle(include_wanted=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one failed cycle is not a dead monitor
                # A blocked organization or a transient database error used to
                # end this task for the life of the process, while the status
                # only said "running: false". The next interval retries.
                self.last_cycle_error = failure_text(exc)[:300]
                logger.exception("Release monitor cycle failed; retrying next interval")
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self.settings.monitor_interval_seconds
                )
                return
            except TimeoutError:
                continue

    async def _run_wanted(self) -> None:
        """Keep backlog deadlines independent of a slow source-refresh cycle."""

        while not self._stop.is_set():
            failed = False
            if self._wanted_search_due():
                try:
                    await self.search_wanted(trigger="scheduled")
                except Exception as exc:  # noqa: BLE001 - one outage is not a dead scheduler
                    failed = True
                    self.last_wanted_search_error = failure_text(exc)[:300]
                    logger.warning(
                        "Wanted scheduler: %s", self.last_wanted_search_error
                    )
            next_at = self._next_wanted_search_at()
            delay = (
                max(
                    1.0,
                    (
                        datetime.fromisoformat(next_at) - datetime.now(UTC)
                    ).total_seconds(),
                )
                if next_at is not None and not failed
                else 60.0
            )
            # Settings are hot-reloaded; observe a shorter interval or newly
            # enabled recovery without waiting for the previous long deadline.
            # A settings change is noticed within five minutes. Waking every
            # minute only to find the search is still hours away is idle work.
            delay = min(delay, 60.0 if failed else 300.0)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                continue

    async def run_cycle(self, *, include_wanted: bool = True) -> dict[str, Any]:
        from tankarr.memory import release_native_heap

        self.service.assert_mutations_allowed()
        self.cycle_active = True
        try:
            return await self._run_cycle(include_wanted=include_wanted)
        finally:
            self.cycle_active = False
            self.suwayomi_batch_active = False
            release_native_heap()

    def _due_series(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Series this cycle may refresh, hot ones and the oldest first."""

        now = now or datetime.now(UTC)
        interval = float(self.settings.monitor_interval_seconds)
        due: list[dict[str, Any]] = []
        for row in self.database.list_monitor_candidates():
            if str(row.get("provider") or "").casefold() == "local":
                continue
            if automatic_updates_paused(row):
                continue
            status = effective_status(row.get("status"), row.get("status_override"))
            mode = str(row.get("monitor_mode") or "none")
            every = (
                series_interval_seconds(status, None, now, interval)
                if mode in FUTURE_MONITOR_MODES
                else WEEKLY_SECONDS
            )
            last = parse_timestamp(row.get("last_checked_at"))
            # A failed series keeps its backoff. A saved mapping error does
            # not pull it forward: the last attempt never reached the source.
            series_due = is_due(
                last,
                every,
                now,
                error=bool(row.get("last_check_error")),
            )
            mapping_error = bool(row.get("mapping_error"))
            mapping_at = parse_timestamp(row.get("oldest_mapping_error_at"))
            mapping_due = (
                mapping_error
                and not row.get("last_check_error")
                and is_due(mapping_at, every, now)
            )
            if not series_due and not mapping_due:
                continue
            provider = str(row.get("provider") or "").casefold()
            full_refresh = mode in FUTURE_MONITOR_MODES
            # Suwayomi starts only for a refresh that will actually read it.
            # A metadata pass, or a recheck of some other provider's error,
            # leaves a healthy Suwayomi mapping alone.
            needs_suwayomi = provider == "suwayomi" or (
                bool(row.get("suwayomi_source"))
                and (full_refresh or bool(row.get("suwayomi_mapping_error")))
            )
            sort_at = last
            if mapping_due and (
                mapping_at is None or (sort_at is not None and mapping_at < sort_at)
            ):
                sort_at = mapping_at
            due.append(
                {
                    "id": str(row["id"]),
                    "monitor_mode": mode,
                    "monitor_initialized": bool(row.get("monitor_initialized")),
                    "hot": is_hot(every, interval),
                    "needs_suwayomi": needs_suwayomi,
                    "last_checked_at": last,
                    "sort_at": sort_at,
                    "series_due": series_due,
                    "mapping_error": mapping_error,
                }
            )
        due.sort(
            key=lambda item: (
                0 if item["hot"] else 1,
                item["sort_at"] is not None,
                item["sort_at"] or datetime.min.replace(tzinfo=UTC),
                item["id"],
            )
        )
        return due

    async def _refresh_budget(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Refresh due series until the cycle budget is spent.

        A refresh asks one mapped source for chapters of one series. It does
        not search, so it does not create catalogue rows for anything else.
        """

        started_at = monotonic()
        budget = float(self.settings.monitor_cycle_budget_seconds)
        timeout = float(self.settings.monitor_series_timeout_seconds)
        reserve_for_cold = any(not item["hot"] for item in items)
        checked = 0
        queued = 0
        deferred = 0
        started = False
        errors: list[dict[str, str]] = []
        for item in items:
            elapsed = monotonic() - started_at
            if should_defer(
                elapsed,
                budget,
                hot=bool(item["hot"]),
                started=started,
                reserve_for_cold=reserve_for_cold,
            ):
                deferred += 1
                continue
            started = True
            manga_id = str(item["id"])
            try:
                async with asyncio.timeout(timeout):
                    if item["monitor_mode"] in FUTURE_MONITOR_MODES:
                        # ``all`` and ``future`` already re-read every mapping.
                        # A stale saved error makes the series due early so
                        # that read is not postponed by a metadata stamp.
                        result = await self.refresh_one(manga_id)
                    elif item.get("mapping_error") and self.release_sources is not None:
                        # ``existing`` and ``none`` do not watch for new
                        # chapters. They still retry a mapping that already
                        # failed, without refreshing the ones that succeeded.
                        await self.release_sources.refresh_mappings(
                            manga_id, monitor_new=False, errors_only=True
                        )
                        if item.get("series_due"):
                            await self.service.refresh_metadata(manga_id)
                            self.database.record_monitor_result(
                                manga_id,
                                initialized=bool(item["monitor_initialized"]),
                            )
                        result = {"queued": 0}
                    else:
                        await self.service.refresh_metadata(manga_id)
                        self.database.record_monitor_result(
                            manga_id,
                            initialized=bool(item["monitor_initialized"]),
                        )
                        result = {"queued": 0}
                checked += 1
                queued += int(result.get("queued") or 0)
            except TimeoutError:
                checked += 1
                message = f"TimeoutError: series refresh exceeded {timeout:g}s"
                self._record_refresh_failure(item, message)
                queued += await self._queue_stranded(manga_id)
                errors.append({"manga_id": manga_id, "error": message})
                logger.warning("Unable to refresh manga %s: %s", manga_id, message)
            except Exception as exc:  # noqa: BLE001 - one title must not stop the cycle
                checked += 1
                message = failure_text(exc)
                self._record_refresh_failure(item, message)
                queued += await self._queue_stranded(manga_id)
                errors.append({"manga_id": manga_id, "error": message})
                logger.warning("Unable to refresh manga %s: %s", manga_id, message)
        if deferred:
            logger.info(
                "Monitor deferred %s series after checking %s (budget %ss)",
                deferred,
                checked,
                budget,
            )
        return {
            "checked": checked,
            "queued": queued,
            "deferred": deferred,
            "errors": errors,
        }

    def _record_refresh_failure(self, item: dict[str, Any], message: str) -> None:
        self.database.record_monitor_result(
            str(item["id"]),
            error=message,
            initialized=bool(item["monitor_initialized"]),
        )

    async def _run_cycle(self, *, include_wanted: bool) -> dict[str, Any]:
        from tankarr.database import utc_now

        checked = 0
        queued = 0
        deferred = 0
        errors: list[dict[str, str]] = []
        try:
            # Before the due list, so a work that just ended is read now.
            queued += (await self.start_completed_series())["queued"]
        except Exception as exc:  # noqa: BLE001 - next cycle retries
            errors.append(
                {
                    "manga_id": "*",
                    "error": f"completed series: {failure_text(exc)}",
                }
            )
        due = self._due_series()
        suwayomi = [item for item in due if item["needs_suwayomi"]]
        other = [item for item in due if not item["needs_suwayomi"]]
        if suwayomi:
            hold = self._suwayomi_hold()
            try:
                await hold.__aenter__()
            except SuwayomiDeferred:
                # Minimum off, or the hold refused to start the server. The
                # series stay due: recording a failure would push them out.
                deferred += len(suwayomi)
                logger.info(
                    "Monitor left %s Suwayomi series for a later cycle",
                    len(suwayomi),
                )
            else:
                try:
                    self.suwayomi_batch_active = True
                    try:
                        part = await self._refresh_budget(suwayomi)
                        if self.during_suwayomi_hold is not None:
                            try:
                                await self.during_suwayomi_hold()
                            except Exception:
                                logger.warning(
                                    "Suwayomi cover batch failed", exc_info=True
                                )
                    finally:
                        self.suwayomi_batch_active = False
                    checked += part["checked"]
                    queued += part["queued"]
                    deferred += part["deferred"]
                    errors.extend(part["errors"])
                finally:
                    await hold.__aexit__(None, None, None)
                # Cleanup runs after the hold is released. The server can stop
                # for the SQL, and a later Wanted pass starts it on its own.
                if self.after_suwayomi_batch is not None:
                    await self.after_suwayomi_batch()
        if other:
            part = await self._refresh_budget(other)
            checked += part["checked"]
            queued += part["queued"]
            deferred += part["deferred"]
            errors.extend(part["errors"])
        wanted_search = None
        if include_wanted and self._wanted_search_due():
            wanted_search = await self.search_wanted(trigger="scheduled")
            if wanted_search["errors"]:
                errors.extend(wanted_search["errors"])
        self.last_cycle_at = utc_now()
        self.last_cycle_checked = checked
        self.last_cycle_deferred = deferred
        self.last_cycle_error = errors[0]["error"] if errors else None
        return {
            "checked": checked,
            "queued": queued + int((wanted_search or {}).get("queued", 0)),
            "deferred": deferred,
            "errors": errors,
            "wanted_search": wanted_search,
        }

    def _wanted_search_due(self) -> bool:
        if not self.settings.wanted_search_enabled:
            return False
        if self.last_wanted_search_at is None:
            return True
        try:
            last = datetime.fromisoformat(self.last_wanted_search_at)
        except ValueError:
            return True
        return datetime.now(UTC) >= last + timedelta(
            seconds=self.settings.wanted_search_interval_seconds
        )

    def _next_wanted_search_at(self) -> str | None:
        if not self.settings.wanted_search_enabled:
            return None
        if self.last_wanted_search_at is None:
            return datetime.now(UTC).isoformat()
        try:
            last = datetime.fromisoformat(self.last_wanted_search_at)
        except ValueError:
            return datetime.now(UTC).isoformat()
        return (
            last + timedelta(seconds=self.settings.wanted_search_interval_seconds)
        ).isoformat()

    def _suwayomi_hold(self) -> AbstractAsyncContextManager[None]:
        if (
            self.suwayomi_session is not None
            and self.settings.suwayomi_enabled
            and self.settings.suwayomi_managed
        ):
            return self.suwayomi_session()
        return nullcontext()

    def seconds_until_suwayomi(self) -> float | None:
        """Seconds until the next pass that starts the managed server.

        Idle shutdown uses this so it does not stop the JVM moments before
        that pass would start it again.
        """

        if not (self.settings.suwayomi_enabled and self.settings.suwayomi_managed):
            return None
        gaps: list[float] = []
        if self.settings.monitor_enabled:
            gaps.append(self._seconds_until_cycle())
        if self.settings.wanted_search_enabled:
            gaps.append(self._seconds_until_wanted())
        if not gaps:
            return None
        return min(gaps)

    def _seconds_until_cycle(self) -> float:
        if self.cycle_active or self.last_cycle_at is None:
            return 0.0
        try:
            last = datetime.fromisoformat(self.last_cycle_at)
        except ValueError:
            return 0.0
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        nxt = last + timedelta(seconds=self.settings.monitor_interval_seconds)
        return (nxt - datetime.now(UTC)).total_seconds()

    def _seconds_until_wanted(self) -> float:
        if self._wanted_search_task is not None and not self._wanted_search_task.done():
            return 0.0
        due = self._next_wanted_search_at()
        if due is None:
            return 0.0
        try:
            when = datetime.fromisoformat(due)
        except ValueError:
            return 0.0
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return (when - datetime.now(UTC)).total_seconds()

    async def search_wanted(self, *, trigger: str = "manual") -> dict[str, Any]:
        """Join an in-flight Wanted pass instead of repeating every source query."""

        current = self._wanted_search_task
        if current is not None and not current.done():
            return dict(await asyncio.shield(current))

        task = asyncio.create_task(
            self._search_wanted_once(trigger=trigger),
            name=f"tankarr-wanted-search-{trigger}",
        )
        self._wanted_search_task = task
        self.wanted_started_at = datetime.now(UTC).isoformat()
        self.wanted_progress = {"processed": 0, "total": 0}
        self.last_wanted_search_error = None

        def clear(completed: asyncio.Task[dict[str, Any]]) -> None:
            if self._wanted_search_task is completed:
                self._wanted_search_task = None
                self.wanted_current_manga_id = None
            if (
                not completed.cancelled()
                and (error := completed.exception()) is not None
            ):
                self.last_wanted_search_error = f"{type(error).__name__}: {error}"[:300]

        task.add_done_callback(clear)
        return dict(await asyncio.shield(task))

    @property
    def wanted_search_running(self) -> bool:
        return self._wanted_search_lock.locked()

    async def _apply_unit_strategy(self, manga_id: str) -> dict[str, Any] | None:
        """Settle the download unit when the service implements it.

        Tests substitute a recording service that only queues releases. A
        missing method leaves that behaviour unchanged.
        """

        apply = getattr(self.service, "apply_unit_strategy", None)
        if apply is None:
            return None
        return await asyncio.to_thread(apply, manga_id)

    @remembers_searches
    async def search_wanted_series(
        self,
        manga_id: str,
        *,
        trigger: str = "add",
        asked_since: datetime | None = None,
    ) -> dict[str, Any]:
        """Climb the recovery ladder for one series right away.

        Sonarr searches a series' missing episodes the moment it is added;
        here the same happens once the add-time discovery has mapped the
        sources and queued what they list. Whatever no source lists is then
        asked of the indexers by chapter and by book, and of the direct
        archives, so the operator sees within minutes what is obtainable and
        what is not - instead of waiting for the six-hourly Wanted pass.

        ``asked_since``: an indexer answer older than this no longer counts,
        so a slot found empty last week is asked for again.
        """

        async with self._wanted_search_lock:
            self._last_book_hunt.pop(manga_id, None)
            # Decide chapters vs volumes before the snapshot, so a series
            # that volumes can finish is not hunted as chapter Wanted.
            await self._apply_unit_strategy(manga_id)
            entries = await asyncio.to_thread(self.service.list_wanted)
            if trigger == "scheduled":
                entries = [
                    entry
                    for entry in entries
                    if not automatic_updates_paused(entry["manga"])
                ]
            entry = next(
                (item for item in entries if str(item["manga"]["id"]) == str(manga_id)),
                None,
            )
            if entry is None:
                return {"trigger": trigger, "manga_id": manga_id, "missing": 0}
            queued = await self.queue_missing(manga_id)
            hunted = await self._hunt_missing_volumes(entry)
            self._last_book_hunt[manga_id] = hunted
            queued += len(hunted.get("grabbed") or [])
            recovered = await self.recover_wanted_slots(
                entry, hunted, asked_since=asked_since
            )
            queued += int(recovered.get("grabbed") or 0)
            if self.settings.assemble_books_automatically:
                queued += await self.queue_missing(manga_id)
            translated = (
                await self.translations.queue_missing(manga_id)
                if self.translations
                else 0
            )
            result = {
                "trigger": trigger,
                "manga_id": manga_id,
                "missing": len(entry["chapters"])
                + int(entry.get("unmapped_expected_count") or 0),
                "queued": queued,
                "searched": int(recovered.get("searched") or 0),
            }
            if translated or trigger == "translation":
                result["translations_queued"] = translated
            logger.info(
                "Searched %s on %s: %s missing, %s queued, %s slots asked",
                entry["manga"].get("title") or manga_id,
                trigger,
                result["missing"],
                result["queued"],
                result["searched"],
            )
            return result

    @remembers_searches
    async def search_slots(
        self, manga_id: str, *, volumes: list[int], chapters: list[str]
    ) -> None:
        """Ask the indexers for these books and chapters, and nothing else.

        Does not wait for a Wanted pass, which can take an hour. The caller
        leaves out a series in ``hunting``: its own search is under way.
        """

        manga = self.database.get_manga(manga_id)
        data = (self.database.get_series_metadata(manga_id) or {}).get("data") or {}
        # A fresh search: the book asked for by an earlier Wanted pass
        # is asked again, not reported from that pass.
        self._last_book_hunt.pop(manga_id, None)
        self.hunting.add(manga_id)
        try:
            if volumes:
                await self._hunt_books(manga, data, volumes)
            for chapter in chapters:
                await self._recover_one_chapter(
                    manga, {"manga_id": manga_id, "chapter": chapter}
                )
        finally:
            self.hunting.discard(manga_id)

    async def _search_wanted_once(self, *, trigger: str) -> dict[str, Any]:
        """Queue every monitored missing release, independently of RSS refresh."""

        async with self._suwayomi_hold():
            return await self._search_wanted_holding(trigger=trigger)

    @remembers_searches
    async def _search_wanted_holding(self, *, trigger: str) -> dict[str, Any]:
        from datetime import UTC, datetime

        from tankarr.database import utc_now
        from tankarr.search_cadence import after_pass, plan_pass

        memo = current_memo() or SearchMemo()
        async with self._wanted_search_lock:
            self._last_book_hunt.clear()
            entries = await asyncio.to_thread(self.service.list_wanted)
            if trigger == "scheduled":
                entries = [
                    entry
                    for entry in entries
                    if not automatic_updates_paused(entry["manga"])
                ]
            missing = sum(
                len(entry["chapters"]) + int(entry.get("unmapped_expected_count") or 0)
                for entry in entries
            )
            # A finished work whose sources have not changed is not looked at
            # every pass: the ladder in search_cadence decides, a person's
            # request overrides it, and a budget bounds every pass.
            now = datetime.now(UTC)
            try:
                states = await asyncio.to_thread(self.database.wanted_search_states)
            except Exception:  # noqa: BLE001 - cadence is an optimisation
                states = {}
            new_slots = await asyncio.to_thread(self._new_wanted_slots, entries, states)
            planned, skipped_not_due = plan_pass(
                entries,
                states,
                now,
                budget=int(getattr(self.settings, "wanted_search_budget", 0) or 0),
                force=trigger != "scheduled",
                new_slots=new_slots.keys(),
            )
            self.wanted_progress = {"processed": 0, "total": len(planned)}
            queued = 0
            discovered = 0
            searched = 0
            errors: list[dict[str, str]] = []
            for entry in planned:
                manga_id = str(entry["manga"]["id"])
                self.wanted_current_manga_id = manga_id
                queued_before, discovered_before = queued, discovered
                memo.next_series()
                try:
                    if self.release_sources is not None:
                        if entry["manga"].get("provider") not in NO_REMOTE_PROVIDERS:
                            await self._refresh_primary_source(
                                manga_id, entry["manga"]["preferred_language"]
                            )
                        if self.before_discovery is not None:
                            try:
                                await self.before_discovery(manga_id)
                            except Exception:  # noqa: BLE001 - discovery still runs
                                logger.debug(
                                    "before_discovery hook failed for %s",
                                    manga_id,
                                    exc_info=True,
                                )
                        discovery = await self.release_sources.discover_and_refresh(
                            manga_id, monitor_new=True
                        )
                        discovered += int(discovery.get("new") or 0)
                    applied = await self._apply_unit_strategy(manga_id)
                    if applied is not None and applied.get("action") != "stay":
                        fresh = await asyncio.to_thread(self.service.list_wanted)
                        entry = next(
                            (
                                item
                                for item in fresh
                                if str(item["manga"]["id"]) == manga_id
                            ),
                            None,
                        )
                    queued += await self.queue_missing(manga_id)
                    if entry is not None:
                        hunted = await self._hunt_missing_volumes(entry)
                        self._last_book_hunt[manga_id] = hunted
                        queued += len(hunted.get("grabbed") or [])
                        recovered = await self.recover_wanted_slots(entry, hunted)
                        queued += int(recovered.get("grabbed") or 0)
                        if self.settings.assemble_books_automatically:
                            queued += await self.queue_missing(manga_id)
                        searched += int(recovered.get("searched") or 0)
                    if self.translations is not None:
                        await self.translations.queue_missing(manga_id)
                except RecoveryBlocked:
                    raise
                except Exception as exc:  # noqa: BLE001 - continue other series
                    message = failure_text(exc)
                    errors.append({"manga_id": manga_id, "error": message})
                    logger.warning(
                        "Unable to recover Wanted releases for %s: %s",
                        manga_id,
                        message,
                    )
                    if manga_id in new_slots:
                        # Answered once, by a failure: these slots are no
                        # longer new, so a series that always fails backs off.
                        for slot_key in new_slots[manga_id]:
                            self.database.record_wanted_attempt(
                                manga_id,
                                slot_key,
                                channel="sources",
                                outcome="error",
                                detail=message[:200],
                            )
                finally:
                    self.wanted_progress["processed"] += 1
                    try:
                        await asyncio.to_thread(
                            self.database.save_wanted_search_state,
                            after_pass(
                                None if manga_id in new_slots else states.get(manga_id),
                                manga_id,
                                datetime.now(UTC),
                                found=queued > queued_before,
                                discovered=discovered > discovered_before,
                                unanswered=memo.failed or memo.spent,
                            ),
                        )
                    except Exception:  # noqa: BLE001 - cadence is an optimisation
                        logger.debug(
                            "Could not record the search cadence", exc_info=True
                        )
            self.wanted_current_manga_id = None
            try:
                await self.probe_book_offers(planned)
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "manga_id": "*",
                        "error": f"book offers: {failure_text(exc)}",
                    }
                )
            try:
                await self.align_chapter_contents()
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "manga_id": "*",
                        "error": f"content alignment: {failure_text(exc)}",
                    }
                )
            try:
                await self.retire_redundant_chapters()
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "manga_id": "*",
                        "error": f"chapter retirement: {failure_text(exc)}",
                    }
                )
            try:
                await self.retire_duplicate_chapter_files()
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "manga_id": "*",
                        "error": f"duplicate cleanup: {failure_text(exc)}",
                    }
                )
            if (assembly := getattr(self, "book_assembly", None)) is not None:
                try:
                    assembled = await assembly.run_automatic()
                    errors.extend(
                        {
                            "manga_id": item["manga_id"],
                            "error": f"book assembly: {item['message']}",
                        }
                        for item in assembled["errors"]
                    )
                except Exception as exc:  # noqa: BLE001 - retry on the next cycle
                    errors.append(
                        {
                            "manga_id": "*",
                            "error": f"book assembly: {failure_text(exc)}",
                        }
                    )
            try:
                await self.track_publication_pauses()
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "manga_id": "*",
                        "error": f"hiatus tracking: {failure_text(exc)}",
                    }
                )
            upgraded = 0
            try:
                upgraded = await self.upgrade_to_preferred_source()
            except Exception as exc:  # noqa: BLE001 - next cycle retries
                errors.append(
                    {
                        "manga_id": "*",
                        "error": f"preferred source upgrade: {failure_text(exc)}",
                    }
                )
            try:
                queued += await self.upgrade_chapters_to_books()
            except Exception as exc:  # noqa: BLE001 - next cycle retries
                errors.append(
                    {
                        "manga_id": "*",
                        "error": f"book upgrade: {failure_text(exc)}",
                    }
                )
            quality = {"measured": 0, "replaced": 0}
            try:
                quality = await self.audit_page_quality()
            except Exception as exc:  # noqa: BLE001 - next cycle retries
                errors.append(
                    {
                        "manga_id": "*",
                        "error": f"page quality: {failure_text(exc)}",
                    }
                )
            queued += int(quality.get("replaced") or 0)
            # A failure the failover already repaired is history, not a
            # problem: it leaves the count so the alert shows what still
            # needs someone.
            forgotten = await asyncio.to_thread(self.database.prune_recovered_failures)
            if forgotten:
                logger.info("Forgot %s failed downloads recovered elsewhere", forgotten)
            result = {
                "trigger": trigger,
                "series": len(planned),
                "skipped_not_due": skipped_not_due,
                "missing": missing,
                "discovered": discovered,
                "searched": searched,
                "queued": queued,
                "upgraded": upgraded,
                "quality": quality,
                "errors": errors,
            }
            self.last_wanted_search_at = utc_now()
            self.last_wanted_search_result = result
            self._persist_wanted_search_state()
            try:
                await self._notify_decisions()
            except Exception:  # noqa: BLE001 - a notification never fails the pass
                logger.debug("Decision notification failed", exc_info=True)
            return result

    def _new_wanted_slots(
        self, entries: list[dict[str, Any]], states: dict[str, Any]
    ) -> dict[str, list[str]]:
        """Missing slots no pass has looked at yet, of series that are waiting.

        Every pass records an answer for each slot it saw, so a slot without
        one appeared since: a new book must not wait out the month its series
        earned by finding nothing for the old gaps.
        """

        from tankarr.wanted_recovery import slot_key_for

        found: dict[str, list[str]] = {}
        for entry in entries:
            manga_id = str(entry["manga"]["id"])
            if manga_id not in states:
                continue  # never searched: already first in line
            slots = [slot_key_for(row) for row in entry.get("chapters") or []]
            if not slots:
                continue
            known = self.database.wanted_attempts(manga_id)
            if new := [slot for slot in slots if slot not in known]:
                found[manga_id] = new
        return found

    async def audit_page_quality(self) -> dict[str, Any]:
        """Measure imported chapters, then replace the unreadable ones."""

        if not getattr(self.settings, "page_quality_recovery_enabled", False):
            return {"measured": 0, "replaced": 0, "kept": 0, "enabled": False}
        audit = await self.service.audit_library_page_quality()
        replaced = 0
        kept = 0
        for manga_id in {str(item["manga_id"]) for item in audit["degraded"]}:
            try:
                outcome = await self.service.recover_degraded_chapters(manga_id)
            except Exception as exc:  # noqa: BLE001 - one series must not stop it
                logger.info("Could not replace degraded chapters: %s", exc)
                continue
            replaced += len(outcome["requeued"])
            kept += len(outcome["kept"])
            for item in outcome["requeued"]:
                await self.worker.enqueue(int(item["job_id"]))
        return {
            "measured": int(audit["measured"]),
            "degraded": len(audit["degraded"]),
            "replaced": replaced,
            "kept": kept,
            "enabled": True,
        }

    torrents: Any = None  # set by the app once the download manager exists
    before_discovery: Any = None  # async hook: install official extensions first

    def _publishers_for(self, manga_id: str) -> tuple[list[str], bool]:
        metadata_row = self.database.get_series_metadata(manga_id)
        data = (metadata_row or {}).get("data") or {}
        publishers: list[str] = []
        for item in data.get("publishers") or []:
            name = (
                str((item or {}).get("name") or "").strip()
                if isinstance(item, dict)
                else str(item or "").strip()
            )
            kind = (
                str((item or {}).get("type") or "").casefold()
                if isinstance(item, dict)
                else ""
            )
            if name and kind in {"english", "en"} and name not in publishers:
                publishers.append(name)
        original = str(data.get("publisher") or "").strip()
        if original and original not in publishers:
            publishers.append(original)
        try:
            single = int(data.get("volume_count") or 0) == 1
        except (TypeError, ValueError):
            single = False
        return publishers, single

    @staticmethod
    def _comic_run(
        manga: dict[str, Any], metadata: dict[str, Any] | None
    ) -> tuple[bool, int | None, int | None]:
        """Whether the series is a comic, the year its run began, and how many
        issues it has once it has ended."""

        from tankarr.series_category import is_comic
        from tankarr.series_summary import publication_summary

        year = int((metadata or {}).get("year") or manga.get("year") or 0) or None
        if not is_comic(manga, metadata):
            return False, year, None
        issues = None
        if publication_summary(manga, metadata)["status"] == "ended":
            issues = (metadata or {}).get("chapter_count")
            if manga.get("expected_count_unit_override") == "chapter":
                issues = manga.get("expected_count_override") or issues
        return True, year, int(issues or 0) or None

    def _listed_run(
        self, manga: dict[str, Any], metadata: dict[str, Any] | None
    ) -> dict[str, Any]:
        """What the catalogue's listing of a comic run tells the release rules."""

        from tankarr.issue_numbers import is_one_shot

        manga_id = str(manga["id"])
        return {
            "issue_dates": self.database.issue_dates(manga_id),
            "rival_dates": self.database.rival_issue_dates(manga_id),
            "collected": self.database.is_collected_run(manga_id),
            "one_shot": is_one_shot(manga, metadata),
        }

    def _creators_for(self, manga_id: str) -> list[str]:
        """The work's authors, as the catalogue names them: a release that
        carries the name ("Black Magic by Masamune Shirow") is corroborated
        by it, and the name may follow the title in the release."""

        metadata_row = self.database.get_series_metadata(manga_id)
        data = (metadata_row or {}).get("data") or {}
        names = []
        for item in data.get("authors") or []:
            name = str(
                item.get("name") if isinstance(item, dict) else item or ""
            ).strip()
            if name and name not in names:
                names.append(name)
        return names

    def _hunt_titles(self, manga: dict[str, Any]) -> list[str]:
        """The catalogue title first, then up to two Latin-script alternates
        ("Dominion" is offered as "Dominion Tank Police"; "The Ghost in the
        Shell" as "Ghost in the Shell"), so the hunt asks by every name the
        indexers actually use."""

        titles = [str(manga.get("title") or "").strip()]
        metadata_row = self.database.get_series_metadata(str(manga["id"]))
        data = (metadata_row or {}).get("data") or {}
        for item in data.get("alternate_titles") or []:
            alias = str(
                item.get("title") if isinstance(item, dict) else item or ""
            ).strip()
            if not alias or alias in titles:
                continue
            if not re.fullmatch(r"[A-Za-z0-9 .,:'!&+/\-]+", alias):
                continue
            if alias.casefold() == titles[0].casefold():
                continue
            titles.append(alias)
            if len(titles) >= 3:
                break
        return titles

    def _volume_count_for(self, manga_id: str) -> int | None:
        """The edition the shelf can complete: the managed English edition
        when the catalogue states one, else the work's own volume count.
        Master Keaton is 18 books in Japan and 12 at VIZ: a raw pack of 18
        must read as "beyond the work", not as eight more books to want."""

        from tankarr.catalogue_consensus import managed_volume_count

        metadata_row = self.database.get_series_metadata(manga_id)
        data = (metadata_row or {}).get("data") or {}
        try:
            language = self.database.get_manga(
                manga_id, include_logical_counts=False
            ).get("preferred_language")
        except KeyError:
            language = None
        managed = managed_volume_count(data, language)
        if managed:
            return managed
        try:
            return int(data.get("volume_count") or 0) or None
        except (TypeError, ValueError):
            return None

    async def probe_book_offers(self, entries: list[dict[str, Any]]) -> int:
        """Ask the indexers which books exist for works followed as chapters.

        A series only reaches Wanted because its current unit cannot complete
        it, so the alternative unit is always worth knowing about: the choice
        follows what the sources can actually deliver, not the status of the
        work. Chapters are discovered from the mapped sources on every pass;
        books live on the indexers and are invisible until asked for, so this
        is the half that has to be probed explicitly.

        Running works are probed too. A work still publishing can already have
        every volume out for the part that is missing here, and refusing to
        look guarantees the unit never changes. Each pass probes a bounded
        number of series - an indexer query is not free - so a long Wanted
        list rotates over successive cycles.
        """

        from tankarr.volume_hunt import probe_offers

        torrents = self.torrents
        if torrents is None or not (
            (torrents.prowlarr.enabled and torrents.prowlarr.configured)
            or getattr(torrents, "direct_available", False)
        ):
            return 0
        probed = 0
        # Resume after the last attempted series, not the first ten on every
        # pass. Use identity rather than an offset so insertion/removal does
        # not shift the rotation while a stable backlog waits its turn.
        start = next(
            (
                index + 1
                for index, entry in enumerate(entries)
                if str(entry["manga"]["id"]) == self._last_book_probe_id
            ),
            0,
        )
        for entry in entries[start:] + entries[:start]:
            manga = self.database.get_manga(str(entry["manga"]["id"]))
            if str(manga.get("preferred_language") or "") != "en":
                continue
            if any(
                row.get("volume") and not row.get("chapter")
                for row in entry.get("chapters") or []
            ):
                continue  # a volumes series: the hunt itself records offers
            if (self._last_book_hunt.get(str(manga["id"])) or {}).get(
                "searched_volumes"
            ):
                continue  # the chapter-to-book hunt records those offers too
            publishers, single = self._publishers_for(str(manga["id"]))
            self._last_book_probe_id = str(manga["id"])
            await probe_offers(
                torrents,
                manga=manga,
                publisher=publishers,
                single_volume=single,
                volume_count=self._volume_count_for(str(manga["id"])),
                creators=self._creators_for(str(manga["id"])),
            )
            probed += 1
            if probed >= self.BOOK_PROBE_PER_CYCLE:
                break
        return probed

    async def retire_redundant_chapters(self) -> int:
        """Once every book of a series is on disk, its chapter files are
        redundant by definition and are removed (the only safe chapter→book
        replacement without a chapter↔volume map)."""

        removed = 0
        for manga in self.database.list_manga():
            try:
                outcome = await self.service.retire_redundant_chapter_files(
                    str(manga["id"])
                )
            except Exception as exc:  # noqa: BLE001 - one series must not stop it
                logger.info(
                    "Could not retire chapters of %s: %s", manga.get("title"), exc
                )
                continue
            removed += int(outcome.get("deleted") or 0)
        return removed

    async def start_completed_series(self) -> dict[str, Any]:
        """Start the series that were waiting for the work to be completed.

        The metadata pass keeps the catalogue status fresh; this step reads
        it. A completed work moves to ``all``: it enters Wanted and the
        operator hears about it once.

        Nothing is queued here while the Wanted search is on. That pass reads
        the sources again and settles books or chapters first; queueing the
        old index now would fetch a thousand loose chapters of a work that is
        out in volumes.
        """

        started: list[str] = []
        queued = 0
        for manga_id in self.database.manga_awaiting_completion():
            manga = self.database.get_manga(manga_id)
            manga["publication_signals"] = self.database.publication_signals(manga_id)
            metadata_row = self.database.get_series_metadata(manga_id)
            metadata = (metadata_row or {}).get("data") or manga.get("metadata")
            if not publication_completed(manga, metadata):
                continue
            if not self.database.start_completed_manga(manga_id):
                continue  # changed by someone else in the meantime
            title = str(manga.get("title") or manga_id)
            started.append(title)
            logger.info("%s is completed; it is wanted from now on", title)
            notifier = getattr(self.service, "notifier", None)
            if notifier is not None:
                await notifier.series_completed(manga)
            if self.settings.wanted_search_enabled:
                continue
            try:
                await self._apply_unit_strategy(manga_id)
                queued += await self.queue_missing(manga_id)
            except Exception as exc:  # noqa: BLE001 - it stays in Wanted
                logger.info("Could not queue %s yet: %s", title, exc)
        return {"started": started, "queued": queued}

    async def track_publication_pauses(self) -> dict[str, Any]:
        """Notice when a work enters or leaves a hiatus and say so.

        MangaBaka, MyAnimeList and MangaUpdates are refreshed by the metadata
        pass. This step compares their cached state with the last one it saw,
        so the operator hears about each transition once. A hiatus never
        changes the source watching interval.
        """

        from tankarr.series_summary import publication_summary

        entered: list[str] = []
        left: list[str] = []
        for manga in self.database.list_manga():
            if automatic_updates_paused(manga):
                continue
            manga_id = str(manga["id"])
            manga["publication_signals"] = self.database.publication_signals(manga_id)
            metadata_row = self.database.get_series_metadata(manga_id)
            metadata = (metadata_row or {}).get("data") or manga.get("metadata")
            summary = publication_summary(manga, metadata)
            paused = bool(summary.get("paused"))
            previous = self.database.record_publication_pause(
                manga_id,
                paused=paused,
                sources=list(summary.get("pause_sources") or []),
            )
            if previous is None or previous["paused"] is None:
                continue  # unchanged, or first sighting: nothing to announce
            title = str(manga.get("title") or manga_id)
            sources = ", ".join(summary.get("pause_sources") or []) or "catalogue"
            if paused:
                entered.append(title)
                logger.info("%s entered a hiatus according to %s", title, sources)
                detail = f"{title} is on hiatus ({sources}). Source monitoring continues at the global interval."
            else:
                left.append(title)
                logger.info(
                    "%s is back from hiatus; source monitoring continues",
                    title,
                )
                detail = f"{title} is publishing again. Source monitoring continues."
            notifier = getattr(self.service, "notifier", None)
            if notifier is not None and getattr(notifier, "configured", False):
                try:
                    await notifier.send(
                        "Hiatus" if paused else "Back from hiatus",
                        detail,
                        tags="pause_button" if paused else "arrow_forward",
                    )
                except Exception as exc:  # noqa: BLE001 - best effort
                    logger.info("Could not announce a hiatus change: %s", exc)
        return {"entered": entered, "left": left}

    async def align_chapter_contents(self, *, max_series: int = 25) -> dict[str, Any]:
        """Read the shelves of mixed series so every chapter file carries a
        verdict about the book it sits in. Cached by content hash, so a
        series costs a read once; bounded per cycle so a big library does
        not hold the cycle."""

        checked = 0
        series = 0
        for manga_id in self.database.manga_ids_with_books_and_chapters():
            if series >= max_series:
                break
            try:
                outcome = await asyncio.to_thread(
                    self.service.align_chapter_contents, manga_id
                )
            except Exception as exc:  # noqa: BLE001 - one series must not stop it
                logger.info("Could not align chapters of %s: %s", manga_id, exc)
                continue
            series += 1
            checked += int(outcome.get("checked") or 0)
        return {"checked": checked, "series": series}

    async def retire_duplicate_chapter_files(
        self, *, max_series: int = 10
    ) -> dict[str, Any]:
        """Delete chapter files whose content the volume↔chapter map proves is
        inside a book already on disk: the book is the better copy (whole,
        one source, the edition the operator chose), so the loose chapters
        are duplicates. Same quarantine path as the "Delete duplicate files"
        button; bounded per cycle so a bad map cannot empty a library."""

        if not getattr(self.settings, "duplicate_cleanup_enabled", False):
            return {"deleted": 0, "series": 0, "enabled": False}
        deleted = 0
        touched = 0
        for manga_id in self.database.manga_ids_with_books_and_chapters():
            if touched >= max_series:
                break
            try:
                duplicates = self.service.duplicate_chapter_files(manga_id)
                suspects = self.service.suspect_covering_volumes(manga_id)
                safe = [
                    item
                    for item in duplicates
                    if str(item.get("duplicate_of_volume") or "") not in suspects
                ]
                if len(safe) < len(duplicates):
                    logger.info(
                        "Kept %d chapter files of %s: their covering book is suspect (%s)",
                        len(duplicates) - len(safe),
                        manga_id,
                        "; ".join(f"v{v}: {why}" for v, why in suspects.items()),
                    )
                # The map says the book holds the chapter; the pages decide.
                await asyncio.to_thread(self.service.align_chapter_contents, manga_id)
                vetoed = self.service.content_blocks_retirement(
                    manga_id, [str(item["id"]) for item in safe]
                )
                if vetoed:
                    logger.info(
                        "Kept %d chapter files of %s: their pages are not inside the book",
                        len(vetoed),
                        manga_id,
                    )
                    safe = [item for item in safe if str(item["id"]) not in vetoed]
                if getattr(self.settings, "book_upgrade_enabled", False):
                    safe = self._proven_whole_books(manga_id, safe)
                    by_volume: dict[str, list[str]] = {}
                    for item in safe:
                        by_volume.setdefault(
                            str(item["duplicate_of_volume"]), []
                        ).append(str(item["id"]))
                    removed = 0
                    for volume, identifiers in by_volume.items():
                        # Recheck the complete set inside the mutation lock.
                        outcome = await self.service.delete_duplicate_chapter_files(
                            manga_id,
                            identifiers,
                            volume=volume,
                            require_complete_book=True,
                            recycle=self.settings.retire_recycle,
                        )
                        removed += int(outcome.get("files_deleted") or 0) + int(
                            outcome.get("files_retired") or 0
                        )
                    deleted += removed
                    touched += int(removed > 0)
                    continue
                if not safe:
                    continue
                outcome = await self.service.delete_duplicate_chapter_files(
                    manga_id,
                    None,
                    only={str(item["id"]) for item in safe},
                    recycle=self.settings.retire_recycle,
                )
            except Exception as exc:  # noqa: BLE001 - one series must not stop it
                logger.info(
                    "Could not remove duplicate chapters of %s: %s", manga_id, exc
                )
                continue
            touched += 1
            gone = int(outcome.get("files_deleted") or 0) + int(
                outcome.get("files_retired") or 0
            )
            deleted += gone
            logger.info(
                "Removed %d chapter files of %s duplicated by volume(s) %s",
                gone,
                manga_id,
                ", ".join(outcome.get("volumes") or []),
            )
        return {"deleted": deleted, "series": touched, "enabled": True}

    def _proven_whole_books(
        self, manga_id: str, candidates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """With chapters treated as placeholders, a book retires its chapter
        files only when the pages prove it holds every one of them. An
        unreadable or unchecked chapter, or one the book lacks, keeps all the
        chapter files of that book, so the work stays readable from them."""

        from tankarr.content_alignment import INSIDE

        verdicts = self.database.content_alignment(manga_id)
        refused: set[str] = set()
        for item in self.service.duplicate_chapter_files(manga_id):
            volume = str(item.get("duplicate_of_volume") or "")
            row = verdicts.get(str(item["id"])) or {}
            if row.get("verdict") != INSIDE or str(row.get("volume") or "") != volume:
                refused.add(volume)
        kept = [
            item
            for item in candidates
            if str(item.get("duplicate_of_volume") or "") not in refused
        ]
        if len(kept) < len(candidates):
            logger.info(
                "Kept the chapter files of %s for book(s) %s: their pages are "
                "not all proven inside the book",
                manga_id,
                ", ".join(sorted(refused)),
            )
        return kept

    async def upgrade_chapters_to_books(
        self, *, max_series: int = 3, cooldown_hours: float = 24
    ) -> int:
        """Hunt books for volumes held only as chapters (opt-in).

        The chapters stay until the book arrives; the duplicate cleanup then
        removes them only when the book's pages prove it holds them. A series
        is searched at most once per cooldown, a few series per pass.
        """

        if not getattr(self.settings, "book_upgrade_enabled", False):
            return 0
        torrents = self.torrents
        if torrents is None or not (
            (torrents.prowlarr.enabled and torrents.prowlarr.configured)
            or getattr(torrents, "direct_available", False)
        ):
            return 0
        attempts = self._book_upgrade_attempts
        now = monotonic()
        grabbed = 0
        searched = 0
        for manga in self.database.list_monitored_manga():
            if searched >= max_series:
                break
            manga_id = str(manga["id"])
            if (
                automatic_updates_paused(manga)
                or str(manga.get("preferred_language") or "") != "en"
                or now - attempts.get(manga_id, -1e12) < cooldown_hours * 3600
            ):
                continue
            books = books_held_as_chapters(
                self.database, self.settings, self.service, manga_id
            )
            if not books:
                continue
            attempts[manga_id] = now
            searched += 1
            metadata_row = self.database.get_series_metadata(manga_id)
            hunted = await self._hunt_books(
                manga, (metadata_row or {}).get("data") or {}, books
            )
            grabbed += len(hunted.get("grabbed") or [])
            if hunted.get("grabbed"):
                logger.info(
                    "Queued %d book(s) of %s to replace its chapter files",
                    len(hunted["grabbed"]),
                    manga.get("title"),
                )
        return grabbed

    async def upgrade_to_preferred_source(self) -> int:
        """Queue explicitly enabled replacements with preferred sources."""

        from tankarr.source_circuit import source_gate_key
        from tankarr.source_upgrade import (
            MAX_UPGRADES_PER_SERIES,
            series_upgrade_candidates,
        )

        def enabled():
            return settings is not None and (
                settings.source_upgrade_enabled or self._profile_upgrades()
            )

        settings = getattr(self.service, "settings", None)
        if not enabled():
            return 0
        queued = 0
        for manga in self.database.list_manga():
            if not enabled():
                break
            candidates = series_upgrade_candidates(self.database, settings, manga)[
                :MAX_UPGRADES_PER_SERIES
            ]
            for release in candidates:
                if not enabled():
                    return queued
                if (
                    self.database.source_retry_at(
                        source_gate_key(
                            release.get("provider"),
                            release.get("source_url"),
                            release.get("source_name"),
                        )
                    )
                    > datetime.now(UTC).timestamp()
                ):
                    continue
                try:
                    job = await self.service.create_manual_download_job(
                        str(release["id"]), replace=True, origin="upgrade"
                    )
                    if job["status"] == "queued":
                        await self.worker.enqueue(int(job["id"]))
                        queued += 1
                except Exception as exc:  # noqa: BLE001 - keep going
                    logger.info(
                        "Official upgrade skipped for %s: %s", release.get("id"), exc
                    )
        return queued

    # Indexer queries cost time and goodwill: one pass recovers at most this
    # many chapter slots per series, newest first, and a long backlog walks
    # forward over successive cycles instead of hammering every indexer.
    # Raised from 10: at 10/series/pass a handful of large backlogs (a few
    # hundred missing chapters each) took weeks to reach a verdict on every
    # slot, so Wanted stayed full of items nobody could tell were obtainable
    # or not. 40/series keeps the per-pass indexer load in the low hundreds
    # of queries even with several such series at once, which self-hosted
    # indexers tolerate at the six-hourly cadence this runs on.
    CHAPTER_RECOVERY_PER_SERIES = 40

    async def recover_wanted_slots(
        self,
        entry: dict[str, Any],
        hunted: dict[str, Any] | None = None,
        *,
        asked_since: datetime | None = None,
    ) -> dict[str, Any]:
        """Walk every wanted slot of one series down the recovery ladder.

        Rung one is free: discovery has just refreshed the mapped sources and
        the Suwayomi catalogue, so a slot that now has a release only needs a
        job, which ``queue_missing`` has already created. What this adds is the
        two rungs nobody was climbing - asking the indexers for the chapter,
        then for the book that contains it - and, for every slot, a record of
        what each rung answered. A Wanted list that cannot say which of its
        entries is obtainable is not a list of work, it is a list of noise.
        """

        from tankarr.chapter_mapping import canonical_number
        from tankarr.wanted_recovery import (
            CHANNEL_INDEXER_BOOK,
            CHANNEL_INDEXER_CHAPTER,
            CHANNEL_SOURCES,
            NOT_OFFERED,
            PENDING,
            QUEUED,
            UNAVAILABLE,
            slot_key_for,
        )

        manga_id = str(entry["manga"]["id"])
        if entry.get("no_sources"):
            return await self._recover_series_without_sources(
                manga_id, asked_since=asked_since
            )
        rows = list(entry.get("chapters") or [])
        # The Wanted snapshot predates queue_missing. A configured provider
        # is not proof that acquisition succeeded: check the resulting jobs.
        active_slots = {
            slot_key_for(release): release
            for release in self.database.preferred_missing_releases(manga_id)
            if release.get("queue_status")
        }
        grabbed = 0
        searched = 0
        chapter_slots: list[dict[str, Any]] = []
        book_slots: list[dict[str, Any]] = []
        for row in rows:
            slot_key = slot_key_for(row)
            active = active_slots.get(slot_key)
            if active is not None:
                self.database.record_wanted_attempt(
                    manga_id,
                    slot_key,
                    channel=CHANNEL_SOURCES,
                    outcome=PENDING if row.get("queue_status") else QUEUED,
                    detail=f"already {active['queue_status']}"
                    if row.get("queue_status")
                    else str(active.get("source_name") or active.get("provider") or ""),
                )
                continue
            if row.get("blocked"):
                # Every source's copy was refused; the indexers and the
                # archive may still hold the book. The slot goes on to those
                # rungs, so it can reach "not obtainable" instead of sitting
                # at "blocked" forever (measured live on four chapters).
                self.database.record_wanted_attempt(
                    manga_id,
                    slot_key,
                    channel=CHANNEL_SOURCES,
                    outcome="blocked",
                    detail=str(row.get("block_reason") or "release blocked"),
                )
                if row.get("chapter"):
                    chapter_slots.append(row)
                elif row.get("volume"):
                    book_slots.append(row)
                continue
            if not row.get("expected") and row.get("provider") != "expected":
                # Indexer offer records can remain after a rejected or
                # deleted import. They are not direct download sources, so
                # they cannot settle Wanted as a queued provider release.
                if not self.service.can_download_release(row):
                    self.database.record_wanted_attempt(
                        manga_id,
                        slot_key,
                        channel=CHANNEL_SOURCES,
                        outcome=NOT_OFFERED,
                        detail="no configured download provider serves this release",
                    )
                    if row.get("chapter"):
                        chapter_slots.append(row)
                    elif row.get("volume"):
                        book_slots.append(row)
                    continue
                self.database.record_wanted_attempt(
                    manga_id,
                    slot_key,
                    channel=CHANNEL_SOURCES,
                    outcome=UNAVAILABLE,
                    detail="source release could not be queued",
                )
                if row.get("chapter"):
                    chapter_slots.append(row)
                elif row.get("volume"):
                    book_slots.append(row)
                continue
            self.database.record_wanted_attempt(
                manga_id,
                slot_key,
                channel=CHANNEL_SOURCES,
                outcome=NOT_OFFERED,
                detail="no mapped source and no installed extension lists it",
            )
            if row.get("chapter"):
                chapter_slots.append(row)
            elif row.get("volume"):
                book_slots.append(row)

        torrents = self.torrents
        indexers_ready = torrents is not None and (
            torrents.prowlarr.enabled and torrents.prowlarr.configured
        )
        manga = self.database.get_manga(manga_id)
        english = str(manga.get("preferred_language") or "") == "en"
        # Internet Archive holds single issues of comics, so an issue can be
        # asked there with Prowlarr off; a manga chapter cannot.
        issues_ready = indexers_ready or (
            getattr(torrents, "direct_available", False)
            and self._comic_run(
                manga, (self.database.get_series_metadata(manga_id) or {}).get("data")
            )[0]
        )
        # A series followed by volume has already been through the book hunt,
        # which *is* its indexer rung: recording what it found is what lets a
        # book slot reach a verdict instead of sitting on one channel forever.
        self._record_book_hunt(
            manga_id,
            book_slots,
            hunted,
            available=(indexers_ready or getattr(torrents, "direct_available", False))
            and english,
        )
        if not chapter_slots:
            return {"grabbed": 0, "searched": 0}
        if not issues_ready or not english:
            reason = (
                "Prowlarr is not configured"
                if not issues_ready
                else "the indexers Tankarr can read are English-only"
            )
            for row in chapter_slots:
                slot_key = slot_key_for(row)
                for channel in (CHANNEL_INDEXER_CHAPTER, CHANNEL_INDEXER_BOOK):
                    self.database.record_wanted_attempt(
                        manga_id,
                        slot_key,
                        channel=channel,
                        outcome=UNAVAILABLE,
                        detail=reason,
                    )
            return {"grabbed": 0, "searched": 0}

        # Slots nobody has asked the indexers about come first, so a backlog
        # of twenty-three chapters walks forward a few at a time instead of
        # re-searching the same five every pass and never reaching the rest.
        # Within each group the newest chapter wins: a reader waiting on a
        # series wants the one that just came out.
        from tankarr.wanted_recovery import recently_answered

        ledger = self.database.wanted_attempts(manga_id)
        # A slot the indexers answered this week is not asked again yet: the
        # searches go to slots still waiting for their first answer.
        chapter_slots = [
            row
            for row in chapter_slots
            if not recently_answered(
                ledger.get(slot_key_for(row), []),
                CHANNEL_INDEXER_CHAPTER,
                asked_since=asked_since,
            )
        ]

        def sort_key(row: dict[str, Any]) -> tuple[int, float]:
            attempts = ledger.get(slot_key_for(row), [])
            asked = any(
                str(item.get("channel")) == CHANNEL_INDEXER_CHAPTER
                and str(item.get("outcome")) != UNAVAILABLE
                for item in attempts
            )
            try:
                recency = -float(str(row.get("chapter")))
            except (TypeError, ValueError):
                recency = 0.0
            return (1 if asked else 0, recency)

        memo = current_memo()
        mode = entry["manga"].get("monitor_mode", manga.get("monitor_mode"))
        for row in sorted(chapter_slots, key=sort_key)[
            : self.CHAPTER_RECOVERY_PER_SERIES
        ]:
            if memo is not None and memo.spent:
                break  # the rest go first in the next pass
            # A search takes seconds per chapter: a person may have stopped
            # the monitoring or removed the series meanwhile.
            try:
                current = self.database.get_manga(manga_id).get("monitor_mode")
            except KeyError:
                break
            if current != mode and current not in BACKLOG_MONITOR_MODES:
                logger.info(
                    "Stopped searching %s: no longer monitored", manga.get("title")
                )
                break
            # Asked per chapter: a feed or a person may have grabbed this one
            # since the Wanted list was read.
            if canonical_number(row.get("chapter")) in self.database.pending_chapters(
                manga_id
            ):
                self.database.record_wanted_attempt(
                    manga_id,
                    slot_key_for(row),
                    channel=CHANNEL_INDEXER_CHAPTER,
                    outcome=PENDING,
                    detail="already downloading",
                )
                continue
            self.hunting.add(manga_id)
            try:
                outcome = await self._recover_one_chapter(manga, row)
            finally:
                self.hunting.discard(manga_id)
            searched += 1
            grabbed += int(outcome.get("grabbed") or 0)
        return {"grabbed": grabbed, "searched": searched}

    async def _recover_series_without_sources(
        self, manga_id: str, *, asked_since: datetime | None = None
    ) -> dict[str, Any]:
        """Ask the indexers for a work no installed source lists at all.

        There is no slot to fill, so nothing is ever grabbed from here: a
        book the indexers offer for an unknown-sized work is a question for
        the operator (Interactive Search), and the verdict is what tells
        Wanted whether that question exists or the work is simply not
        obtainable anywhere Tankarr can reach.
        """

        from tankarr.volume_hunt import _title_leads
        from tankarr.wanted_recovery import (
            AMBIGUOUS,
            CHANNEL_INDEXER_BOOK,
            CHANNEL_SOURCES,
            ERROR,
            NOT_OFFERED,
            SERIES_SLOT,
            UNAVAILABLE,
            recently_answered,
            series_queries,
        )

        self.database.record_wanted_attempt(
            manga_id,
            SERIES_SLOT,
            channel=CHANNEL_SOURCES,
            outcome=NOT_OFFERED,
            detail="no installed extension lists this work",
        )
        torrents = self.torrents
        manga = self.database.get_manga(manga_id)
        indexers_ready = torrents is not None and (
            torrents.prowlarr.enabled and torrents.prowlarr.configured
        )
        english = str(manga.get("preferred_language") or "") == "en"
        if not indexers_ready or not english:
            self.database.record_wanted_attempt(
                manga_id,
                SERIES_SLOT,
                channel=CHANNEL_INDEXER_BOOK,
                outcome=UNAVAILABLE,
                detail=(
                    "Prowlarr is not configured"
                    if not indexers_ready
                    else "the indexers Tankarr can read are English-only"
                ),
            )
            return {"grabbed": 0, "searched": 0}
        ledger = self.database.wanted_attempts(manga_id)
        if recently_answered(
            ledger.get(SERIES_SLOT, []), CHANNEL_INDEXER_BOOK, asked_since=asked_since
        ):
            return {"grabbed": 0, "searched": 0}
        publishers, _single = self._publishers_for(manga_id)
        pooled: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        for query in series_queries(str(manga["title"]), publishers)[:2]:
            try:
                result = await torrents.search(
                    manga_id, query, limit=75, _include_download_ref=True
                )
            except Exception as exc:  # noqa: BLE001 - next query / next cycle
                errors.append(failure_text(exc)[:120])
                continue
            errors.extend(str(error)[:200] for error in result.get("errors") or [])
            for release in result.get("results") or []:
                # "Happy!" also matches an Ikigai PDF and a weekend
                # magazine: only a release named after the work is an offer.
                if not _title_leads(
                    str(manga["title"]), str(release.get("title") or "")
                ):
                    continue
                pooled.setdefault(str(release.get("id")), release)
        if not pooled and errors:
            outcome, detail = ERROR, "; ".join(errors[:2])
        elif pooled:
            outcome = AMBIGUOUS
            detail = (
                f"{len(pooled)} indexer release(s) carry this title; with no "
                "catalogue size nothing can be taken alone - use Interactive Search"
            )
        else:
            outcome, detail = NOT_OFFERED, "no indexer offers this work"
        self.database.record_wanted_attempt(
            manga_id,
            SERIES_SLOT,
            channel=CHANNEL_INDEXER_BOOK,
            outcome=outcome,
            detail=detail,
        )
        return {"grabbed": 0, "searched": 1}

    async def _notify_decisions(self) -> None:
        """Tell the operator, once, about each new thing only they can settle."""

        notifier = getattr(self.service, "notifier", None)
        if notifier is None or not self.settings.ntfy_on_decision_needed:
            return
        try:
            stored = self.database.get_setting_overrides()
            raw = stored.get(DECISIONS_NOTIFIED_SETTING) or ""
            known = json.loads(raw) if raw else {}
        except Exception:  # noqa: BLE001 - a corrupt memo is an empty memo
            known = {}
        known_exhausted = set(known.get("exhausted") or [])
        known_reviews = set(known.get("reviews") or [])

        exhausted: dict[str, str] = {}
        for entry in await asyncio.to_thread(self.service.list_wanted):
            title = str(entry["manga"]["title"])
            manga_id = str(entry["manga"]["id"])
            if (entry.get("recovery") or {}).get("verdict") == "exhausted":
                exhausted[f"{manga_id}:series"] = f"{title} (no source lists it)"
            for chapter in entry.get("chapters") or []:
                if (chapter.get("recovery") or {}).get("verdict") != "exhausted":
                    continue
                slot = str(chapter.get("slot_key") or chapter.get("id"))
                label = (
                    f"c{chapter['chapter']}"
                    if chapter.get("chapter")
                    else f"v{chapter.get('volume')}"
                )
                exhausted[f"{manga_id}:{slot}"] = f"{title} {label}"
        reviews = {
            str(review["id"]): f"{review.get('manga_title') or ''}: "
            f"{review.get('release_title') or review.get('title') or ''}"
            for review in self.database.list_match_reviews(open_only=True)
        }
        new_exhausted = [
            exhausted[key] for key in exhausted if key not in known_exhausted
        ]
        new_reviews = [reviews[key] for key in reviews if key not in known_reviews]
        if new_exhausted or new_reviews:
            lines: list[str] = []
            if new_exhausted:
                lines.append(
                    f"Not obtainable ({len(new_exhausted)}): "
                    + ", ".join(new_exhausted[:8])
                    + (" …" if len(new_exhausted) > 8 else "")
                )
            if new_reviews:
                lines.append(
                    f"Match reviews ({len(new_reviews)}): "
                    + "; ".join(item[:80] for item in new_reviews[:5])
                    + (" …" if len(new_reviews) > 5 else "")
                )
            summary_parts = []
            if new_exhausted:
                summary_parts.append(f"{len(new_exhausted)} not obtainable")
            if new_reviews:
                summary_parts.append(f"{len(new_reviews)} to review")
            await notifier.decision_needed(", ".join(summary_parts), "\n".join(lines))
        try:
            self.database.save_setting(
                DECISIONS_NOTIFIED_SETTING,
                json.dumps(
                    {"exhausted": sorted(exhausted), "reviews": sorted(reviews)},
                    separators=(",", ":"),
                ),
            )
        except Exception:  # noqa: BLE001 - the memo is advisory
            logger.debug("Could not persist the decision memo", exc_info=True)

    def _record_book_hunt(
        self,
        manga_id: str,
        book_slots: list[dict[str, Any]],
        hunted: dict[str, Any] | None,
        *,
        available: bool,
    ) -> None:
        """Write what the book hunt answered for each wanted volume slot."""

        from tankarr.wanted_recovery import (
            CHANNEL_INDEXER_BOOK,
            UNAVAILABLE,
            book_hunt_outcome,
            slot_key_for,
        )

        if not book_slots:
            return
        for row in book_slots:
            volume = str(row.get("volume") or "")
            if not available:
                outcome, detail = UNAVAILABLE, "Prowlarr is not configured"
            else:
                outcome, detail = book_hunt_outcome(hunted, volumes=[volume])
            self.database.record_wanted_attempt(
                manga_id,
                slot_key_for(row),
                channel=CHANNEL_INDEXER_BOOK,
                outcome=outcome,
                detail=detail,
            )

    async def _recover_one_chapter(
        self, manga: dict[str, Any], row: dict[str, Any], *, by_hand: bool = False
    ) -> dict[str, Any]:
        """Ask the indexers for one chapter, then for the book that holds it.

        ``by_hand`` is a person asking for this chapter, monitored or not.
        """

        from tankarr.internet_archive import PROVIDER_NAME as DIRECT_PROVIDER
        from tankarr.pending_releases import SlotFilled, grab_or_wait
        from tankarr.release_decision import search_years
        from tankarr.series_summary import publication_summary
        from tankarr.torrent_utils import already_answered
        from tankarr.volume_hunt import automatic_candidates, hunt_volumes
        from tankarr.wanted_recovery import (
            AMBIGUOUS,
            CHANNEL_INDEXER_BOOK,
            CHANNEL_INDEXER_CHAPTER,
            ERROR,
            GRABBED,
            NOT_OFFERED,
            PENDING,
            book_hunt_outcome,
            chapter_queries,
            containing_volumes,
            in_no_book_yet,
            issue_queries,
            merge_book_hunts,
            pick_chapter_release,
            slot_key_for,
        )

        manga_id = str(manga["id"])
        metadata = (self.database.get_series_metadata(manga_id) or {}).get("data")
        publication = publication_summary(manga, metadata)
        continuing = publication["status"] == "continuing" or publication["paused"]
        slot_key = slot_key_for(row)
        chapter = str(row.get("chapter"))
        publishers, single = self._publishers_for(manga_id)
        torrents = self.torrents
        pooled: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        # Complete volumes only: never ask the indexers for the chapter
        # itself; go straight to the book that holds it.
        volumes_only = bool(getattr(self.database, "enforce_complete_volumes", False))
        title = str(manga["title"])
        titles = tuple(self._hunt_titles(manga))
        comic, year, issue_count = self._comic_run(manga, metadata)
        run = self._listed_run(manga, metadata) if comic else {}

        def pick() -> tuple[dict[str, Any] | None, str]:
            return pick_chapter_release(
                list(pooled.values()),
                title=title,
                aliases=titles[1:] if comic else (),
                chapter=chapter,
                publisher=publishers,
                comic=comic,
                year=year,
                issue_count=issue_count,
                **run,
            )

        if volumes_only:
            queries = []
        elif comic:
            queries = issue_queries(
                title,
                chapter,
                titles[1:],
                collected=run["collected"],
                years=search_years(chapter, title, year, run["issue_dates"]),
            )
        else:
            queries = chapter_queries(title, chapter, publishers)
        answers: dict[str, int | None] = {}
        for query in queries:
            if comic and already_answered(query, answers):
                continue
            try:
                # Indexers only for a manga chapter: archive.org holds its
                # books and is asked once per pass by the book rung. A comic
                # issue is a file of its own there, so it is asked too.
                result = await torrents.search(
                    manga_id,
                    query,
                    limit=75,
                    _include_download_ref=True,
                    sources=("prowlarr", DIRECT_PROVIDER) if comic else ("prowlarr",),
                )
            except Exception as exc:  # noqa: BLE001 - next query / next cycle
                errors.append(failure_text(exc)[:120])
                continue
            errors.extend(str(error)[:200] for error in result.get("errors") or [])
            if not result.get("errors"):
                answers[query] = result.get("received")
            for release in automatic_candidates(
                result.get("results") or [],
                self.settings,
                self.database.profile_for(manga),
            ):
                pooled.setdefault(str(release.get("id")), release)
            chosen, _reason = pick()
            if chosen is not None:
                break
        chosen, reason = pick()
        self._queue_indexer_reviews(manga_id, pooled.values())
        self._record_judgements(
            list(pooled.values()),
            manga_id=manga_id,
            titles=titles if comic else (title,),
            chapters=frozenset({chapter}),
            publishers=tuple(publishers),
            # A comic issue is judged by its run, as the search judged it.
            comic=comic,
            year=year,
            issue_count=issue_count,
            **run,
        )
        if chosen is not None:
            try:
                job = await grab_or_wait(
                    torrents, manga_id, chosen, chapter=chapter, by_hand=by_hand
                )
                if job is None:
                    self.database.record_wanted_attempt(
                        manga_id,
                        slot_key,
                        channel=CHANNEL_INDEXER_CHAPTER,
                        outcome=PENDING,
                        detail=f"waiting for a better release: {chosen['title']}"[:200],
                    )
                    return {"grabbed": 0}
                self.database.update_torrent_download(job["id"], chapter_hint=chapter)
                self.database.record_wanted_attempt(
                    manga_id,
                    slot_key,
                    channel=CHANNEL_INDEXER_CHAPTER,
                    outcome=GRABBED,
                    detail=str(chosen.get("title") or "")[:200],
                )
                return {"grabbed": 1}
            except SlotFilled as exc:
                self.database.record_wanted_attempt(
                    manga_id,
                    slot_key,
                    channel=CHANNEL_INDEXER_CHAPTER,
                    outcome=PENDING,
                    detail=str(exc),
                )
                return {"grabbed": 0}
            except Exception as exc:  # noqa: BLE001 - the book rung still runs
                self.database.record_wanted_attempt(
                    manga_id,
                    slot_key,
                    channel=CHANNEL_INDEXER_CHAPTER,
                    outcome=ERROR,
                    detail=failure_text(exc)[:200],
                )
        elif not volumes_only:
            reviewed = any(release.get("_review") for release in pooled.values())
            outcome = AMBIGUOUS if reviewed else ERROR if errors else NOT_OFFERED
            self.database.record_wanted_attempt(
                manga_id,
                slot_key,
                channel=CHANNEL_INDEXER_CHAPTER,
                outcome=outcome,
                detail="; ".join(errors[:2]) if outcome == ERROR else reason,
            )

        # A chapter nobody scanned separately is often inside a book somebody
        # released. Only the catalogue's chapter↔volume map may say which one:
        # a volume number written in a chapter title is a hint, not a fact.
        chapter_map = self.database.chapter_map(manga_id)
        if in_no_book_yet(manga, metadata, chapter, chapter_map):
            self.database.record_wanted_attempt(
                manga_id,
                slot_key,
                channel=CHANNEL_INDEXER_BOOK,
                outcome=NOT_OFFERED,
                detail="no published book holds this chapter yet",
            )
            return {"grabbed": 0}
        volumes = containing_volumes(chapter, chapter_map)
        if not volumes:
            # For continuing works the book hunt waits until chapter search
            # has failed. Without a map it may ask for any missing book,
            # once per pass; estimates never claim to identify its contents.
            hunted = self._last_book_hunt.get(manga_id) or {}
            newly_grabbed = 0
            if continuing and not (
                hunted.get("searched_volumes") or hunted.get("pending_volumes")
            ):
                additional = await self._hunt_missing_volumes(
                    {"manga": manga, "chapters": [row]},
                    chapter_fallback=True,
                    by_hand=by_hand,
                )
                newly_grabbed = len(additional.get("grabbed") or [])
                hunted = merge_book_hunts(hunted, additional)
                self._last_book_hunt[manga_id] = hunted
            outcome, detail = book_hunt_outcome(hunted)
            self.database.record_wanted_attempt(
                manga_id,
                slot_key,
                channel=CHANNEL_INDEXER_BOOK,
                outcome=outcome,
                detail=detail,
            )
            return {"grabbed": newly_grabbed}
        owned = {
            int(float(str(release["volume"])))
            for release in self.database.list_chapters(
                manga_id, str(manga["preferred_language"])
            )
            if release.get("downloaded")
            and str(release.get("release_unit") or "chapter") == "volume"
            and str(release.get("volume") or "").replace(".", "", 1).isdecimal()
        }
        wanted_books = [volume for volume in volumes if volume not in owned]
        if not wanted_books:
            self.database.record_wanted_attempt(
                manga_id,
                slot_key,
                channel=CHANNEL_INDEXER_BOOK,
                outcome=NOT_OFFERED,
                detail=f"book {volumes[0]} is already in the library",
            )
            return {"grabbed": 0}
        try:
            hunted = self._last_book_hunt.get(manga_id) or {}
            already_searched = set(hunted.get("searched_volumes") or []) | set(
                hunted.get("pending_volumes") or []
            )
            unsearched_books = sorted(set(wanted_books) - already_searched)
            newly_grabbed = 0
            if unsearched_books:
                if continuing:
                    additional = await self._hunt_missing_volumes(
                        {"manga": manga, "chapters": [row]},
                        chapter_fallback=True,
                        by_hand=by_hand,
                    )
                else:
                    additional = await hunt_volumes(
                        torrents,
                        manga=manga,
                        missing_volumes=unsearched_books,
                        publisher=publishers,
                        single_volume=single,
                        volume_count=self._volume_count_for(str(manga["id"])),
                        creators=self._creators_for(str(manga["id"])),
                        by_hand=by_hand,
                    )
                merged = merge_book_hunts(hunted, additional)
                newly_grabbed = len(merged["grabbed"]) - len(
                    hunted.get("grabbed") or []
                )
                hunted = merged
                self._last_book_hunt[manga_id] = hunted
        except Exception as exc:  # noqa: BLE001 - next cycle retries
            self.database.record_wanted_attempt(
                manga_id,
                slot_key,
                channel=CHANNEL_INDEXER_BOOK,
                outcome=ERROR,
                detail=failure_text(exc)[:200],
            )
            return {"grabbed": 0}
        outcome, detail = book_hunt_outcome(hunted, volumes=wanted_books)
        self.database.record_wanted_attempt(
            manga_id,
            slot_key,
            channel=CHANNEL_INDEXER_BOOK,
            outcome=outcome,
            detail=detail,
        )
        return {"grabbed": newly_grabbed}

    def _record_judgements(self, releases: list[dict[str, Any]], **wanted: Any) -> None:
        from tankarr.release_decision import SeriesWanted, judge_slots
        from tankarr.slot_history import record_judgements

        record_judgements(
            self.database,
            wanted["manga_id"],
            judge_slots(releases, SeriesWanted(**wanted)),
        )

    def _queue_indexer_reviews(
        self, manga_id: str, releases: Iterable[dict[str, Any]]
    ) -> None:
        """Keep the near-misses the picker refused as questions, not as noise."""

        for release in releases:
            note = release.get("_review")
            if not note:
                continue
            try:
                self.database.add_match_review(
                    manga_id,
                    kind="release",
                    provider=str(release.get("provider") or "prowlarr"),
                    candidate_id=str(release.get("id")),
                    title=str(release.get("title") or ""),
                    source_name=release.get("indexer"),
                    source_url=release.get("source_url"),
                    confidence=0.6,
                    reason=str(note),
                    payload={
                        key: value
                        for key, value in release.items()
                        if not key.startswith("_review")
                    }
                    | (
                        {"issue": release["_review_issue"]}
                        if release.get("_review_issue")
                        else {}
                    ),
                    resolution=release.get("_review_resolution"),
                )
            except Exception:  # noqa: BLE001 - reviews are best effort
                logger.debug("Could not queue a release review", exc_info=True)

    def series_wanted(
        self, manga_id: str, entry: dict[str, Any] | None = None
    ) -> SeriesWanted:
        """What one series is missing, as the release rules judge it.

        ``entry`` is its Wanted row; without one the Wanted list is read. This
        is the only place that turns Wanted rows into slots for releases that
        were not searched for: a manual search, a feed, a push.
        """

        from tankarr.chapter_mapping import canonical_number
        from tankarr.release_decision import SeriesWanted

        manga = self.database.get_manga(manga_id)
        if entry is None:
            entry = next(
                (
                    item
                    for item in self.service.list_wanted()
                    if str(item["manga"]["id"]) == manga_id
                ),
                {"manga": manga, "chapters": []},
            )
        volumes_only = bool(getattr(self.database, "enforce_complete_volumes", False))
        pending = self.database.pending_chapters(manga_id)
        publishers, _single = self._publishers_for(manga_id)
        metadata = (self.database.get_series_metadata(manga_id) or {}).get("data")
        comic, year, issue_count = self._comic_run(manga, metadata)
        run = self._listed_run(manga, metadata) if comic else {}
        return SeriesWanted(
            manga_id=manga_id,
            titles=tuple(self._hunt_titles(manga)),
            volumes=frozenset(self._missing_books(entry, manga)[0]),
            chapters=frozenset(
                str(row["chapter"])
                for row in entry.get("chapters") or []
                if row.get("chapter")
                and not row.get("queue_status")
                and canonical_number(row["chapter"]) not in pending
            ),
            publishers=tuple(publishers),
            creators=tuple(self._creators_for(manga_id)),
            volume_count=self._volume_count_for(manga_id),
            volumes_only=volumes_only,
            profile=self.database.profile_for(manga),
            comic=comic,
            year=year,
            issue_count=issue_count,
            **run,
        )

    @property
    def replaces_revisions(self) -> bool:
        settings = getattr(self, "settings", None)
        return bool(getattr(settings, "release_revision_upgrades_enabled", False))

    def _profile_upgrades(self) -> bool:
        profiles = self.database.list_quality_profiles()
        return any(profile.get("upgrades") for profile in profiles)

    def replaceable_series(self) -> dict[str, dict[str, Any]]:
        """The series in which a better release or a revision may replace a file."""

        revisions = self.replaces_revisions
        if not revisions and not self._profile_upgrades():
            return {}
        known = self.database.series_with_known_releases()
        return {
            str(manga["id"]): manga
            for manga in self.database.list_manga()
            if str(manga["id"]) in known
            and manga.get("monitored")
            and str(manga.get("preferred_language") or "") == "en"
            and not automatic_updates_paused(manga)
            and (
                revisions
                or ((profile := self.database.profile_for(manga)) and profile.upgrades)
            )
        }

    def still_replaceable(self, manga_id: str) -> bool:
        """Whether files of the series may be replaced now, not when listed."""

        try:
            manga = self.database.get_manga(manga_id)
        except KeyError:
            return False
        return bool(manga.get("monitored")) and not automatic_updates_paused(manga)

    def replaceable_files(
        self, manga: dict[str, Any]
    ) -> tuple[SeriesWanted, list[Held]]:
        """The files of one series, without those already being replaced."""

        from tankarr.release_upgrade import held_files

        manga_id = str(manga["id"])
        chapters = self.database.pending_chapters(manga_id)
        volumes = self.database.pending_book_volumes([manga_id]).get(manga_id, set())
        held = [
            item
            for item in held_files(self.database.list_chapters(manga_id, "en"))
            if (
                item.chapter not in chapters
                if item.chapter
                else item.volume not in volumes
            )
        ]
        return self.series_wanted(manga_id, {"manga": manga, "chapters": []}), held

    def _missing_books(
        self,
        entry: dict[str, Any],
        manga: dict[str, Any],
        *,
        chapter_fallback: bool = False,
    ) -> tuple[list[int], list[int]]:
        """The books to look for, and those already on their way."""

        from tankarr.series_summary import publication_summary
        from tankarr.wanted_recovery import in_no_book_yet

        metadata_row = self.database.get_series_metadata(str(manga["id"]))
        data = (metadata_row or {}).get("data") or {}
        chapter_map = self.database.chapter_map(str(manga["id"]))
        publication = publication_summary(manga, data)
        continuing = publication["status"] == "continuing" or publication["paused"]
        current = self.database.preferred_missing_releases(str(manga["id"]))
        offered_chapters = {
            str(release["chapter"])
            for release in current
            if release.get("chapter") is not None and not release.get("blocked")
        }
        missing: list[int] = []
        chapter_gaps: list[str] = []
        for row in entry.get("chapters") or []:
            if row.get("queue_status"):
                continue
            if row.get("chapter"):
                if continuing and str(row["chapter"]) in offered_chapters:
                    continue
                if (
                    continuing
                    and not chapter_fallback
                    and self.torrents.prowlarr.enabled
                    and self.torrents.prowlarr.configured
                ):
                    # _recover_one_chapter tries the numbered release first.
                    continue
                if in_no_book_yet(manga, data, str(row["chapter"]), chapter_map):
                    continue  # no book can fill this gap
                # A blocked chapter is a gap too: every copy was refused.
                chapter_gaps.append(str(row["chapter"]))
                continue
            if row.get("blocked") or not row.get("volume"):
                continue
            try:
                missing.append(int(float(str(row["volume"]))))
            except ValueError:
                continue
        if chapter_gaps:
            missing.extend(self._books_holding(manga, chapter_gaps))
        if int(entry.get("unmapped_expected_count") or 0) > 0:
            # The catalogue counts chapters no source numbers: nothing to
            # name, so every book not on disk is asked for.
            missing.extend(self._books_holding(manga, []))
        missing = sorted(set(missing))
        if not missing:
            return [], []
        taken = books_in_progress(
            self.database, self.settings, str(manga["id"]), current
        )
        pending = [volume for volume in missing if str(volume) in taken]
        missing = [volume for volume in missing if str(volume) not in taken]
        return missing, pending

    async def _hunt_missing_volumes(
        self,
        entry: dict[str, Any],
        *,
        chapter_fallback: bool = False,
        by_hand: bool = False,
    ) -> dict[str, Any]:
        """Ask the indexers and the archive for the books that would fill the gaps.

        Every series is asked by book, whatever unit it follows: a chapter no
        source offers may sit inside a volume an indexer or archive.org
        holds, and the release that completes the work is the one kept. The
        catalogue's chapter↔volume map says which book holds a missing
        chapter; without a map, every book not on disk is a candidate.
        """

        torrents = self.torrents
        if torrents is None or not (
            (torrents.prowlarr.enabled and torrents.prowlarr.configured)
            or getattr(torrents, "direct_available", False)
        ):
            return {"grabbed": [], "errors": [], "searched_volumes": []}
        manga = self.database.get_manga(str(entry["manga"]["id"]))
        if str(manga.get("preferred_language") or "") != "en":
            return {"grabbed": [], "errors": [], "searched_volumes": []}
        missing, pending = self._missing_books(
            entry, manga, chapter_fallback=chapter_fallback
        )
        if not missing:
            return {
                "grabbed": [],
                "errors": [],
                "searched_volumes": [],
                "pending_volumes": pending,
            }
        data = (self.database.get_series_metadata(str(manga["id"])) or {}).get("data")
        self.hunting.add(str(manga["id"]))
        try:
            hunted = await self._hunt_books(manga, data or {}, missing, by_hand=by_hand)
        finally:
            self.hunting.discard(str(manga["id"]))
        hunted["pending_volumes"] = pending
        return hunted

    async def _hunt_books(
        self,
        manga: dict[str, Any],
        data: dict[str, Any],
        missing: list[int],
        *,
        by_hand: bool = False,
    ) -> dict[str, Any]:
        """Search the indexers for these books, by every title the work has."""

        from tankarr.volume_hunt import MAX_VOLUME_QUERIES_PER_PASS, hunt_volumes

        torrents = self.torrents
        # English edition publishers first (that is how the releases are
        # named), then the original one.
        publishers: list[str] = []
        for item in data.get("publishers") or []:
            name = (
                str((item or {}).get("name") or "").strip()
                if isinstance(item, dict)
                else str(item or "").strip()
            )
            kind = (
                str((item or {}).get("type") or "").casefold()
                if isinstance(item, dict)
                else ""
            )
            if name and kind in {"english", "en"} and name not in publishers:
                publishers.append(name)
        original = str(data.get("publisher") or "").strip()
        if original and original not in publishers:
            publishers.append(original)
        volume_count = self._volume_count_for(str(manga["id"]))
        creators = self._creators_for(str(manga["id"]))
        hunted: dict[str, Any] = {"grabbed": [], "errors": [], "searched_volumes": []}
        # By every name the indexers use: the catalogue title, then the
        # Latin alternates, until the books are grabbed.
        titles = self._hunt_titles(manga)
        remaining = sorted(set(missing))
        for title in titles:
            attempt = await hunt_volumes(
                torrents,
                manga={**manga, "title": title},
                missing_volumes=remaining,
                publisher=publishers,
                single_volume=volume_count == 1,
                volume_count=volume_count,
                creators=creators,
                max_book_queries=MAX_VOLUME_QUERIES_PER_PASS // len(titles),
                by_hand=by_hand,
            )
            hunted = {
                **attempt,
                "grabbed": [*hunted["grabbed"], *(attempt.get("grabbed") or [])],
                "errors": [*hunted["errors"], *(attempt.get("errors") or [])],
                "searched_volumes": sorted(
                    {
                        *hunted["searched_volumes"],
                        *(attempt.get("searched_volumes") or []),
                    }
                ),
            }
            # A pack has no single ``volume``: every book it covers is taken,
            # or the next title grabs the same books again one by one.
            taken = {
                str(number)
                for book in hunted["grabbed"]
                for number in (book.get("volumes") or [book.get("volume")])
            }
            remaining = [v for v in remaining if str(v) not in taken]
            if not remaining:
                break
        return hunted

    def _books_holding(self, manga: dict[str, Any], chapters: list[str]) -> list[int]:
        """The volumes a book hunt should ask for, given these missing chapters."""

        from tankarr.chapter_map import chapters_by_volume
        from tankarr.chapter_mapping import canonical_number

        manga_id = str(manga["id"])
        wanted = {canonical_number(chapter) or str(chapter) for chapter in chapters}
        by_volume = (
            chapters_by_volume(self.database.chapter_map(manga_id)) if wanted else {}
        )
        volumes: set[int] = set()
        mapped_any = False
        for volume, held in by_volume.items():
            try:
                number = int(float(str(volume)))
            except ValueError:
                continue
            if held & wanted:
                mapped_any = True
                volumes.add(number)
        if mapped_any:
            return sorted(volumes)
        # No map places these chapters: every book the catalogue counts that
        # is not on disk is a candidate, and the import sorts out overlap.
        metadata_row = self.database.get_series_metadata(manga_id)
        data = (metadata_row or {}).get("data") or {}
        try:
            volume_count = int(data.get("volume_count") or 0)
        except (TypeError, ValueError):
            volume_count = 0
        if volume_count <= 0:
            return []
        owned: set[int] = set()
        for release in self.database.list_chapters(
            manga_id, str(manga["preferred_language"])
        ):
            if not release.get("downloaded"):
                continue
            if str(release.get("release_unit") or "chapter") != "volume":
                continue
            try:
                owned.add(int(float(str(release.get("volume")))))
            except (TypeError, ValueError):
                continue
        return [number for number in range(1, volume_count + 1) if number not in owned]

    async def _refresh_primary_source(
        self, manga_id: str, language: str
    ) -> dict[str, Any]:
        manga = self.database.get_manga(manga_id)
        try:
            return await self.service.refresh_manga(manga_id, language)
        except RecoveryBlocked:
            raise
        except Exception as exc:
            if PRIMARY_SOURCE_FAILURE_NOTE not in getattr(exc, "__notes__", ()):
                raise
            # The service records this request failure in source health.
            # Keep retrying it on later passes while other sources can fill
            # the series now; local mutation errors must still fail the pass.
            logger.info("Primary source unavailable for %s: %s", manga_id, exc)
            return {
                "manga_id": manga_id,
                "language": language,
                "monitor_mode_before": manga["monitor_mode"],
                "seen": 0,
                "new_chapter_ids": [],
            }

    async def refresh_one(self, manga_id: str) -> dict[str, Any]:
        manga = self.database.get_manga(manga_id)
        was_initialized = manga["monitor_initialized"]
        result = await self._refresh_primary_source(
            manga_id, manga["preferred_language"]
        )
        watched = (
            was_initialized and result["monitor_mode_before"] in FUTURE_MONITOR_MODES
        )
        found_new = self._unqueued_new.get(manga_id, []) if watched else []
        found_new.extend(result.get("new_chapter_ids") or [])
        if watched:
            # These releases are stored now, so the next refresh no longer
            # sees them as new. Remember them until they are queued: a slow
            # mapped source may cancel this refresh before that.
            self._unqueued_new[manga_id] = found_new
        if self.release_sources is not None:
            mapped = await self.release_sources.refresh_mappings(
                manga_id,
                monitor_new=result["monitor_mode_before"] in FUTURE_MONITOR_MODES,
                stored_new=found_new,
            )
            result["seen"] = int(result.get("seen") or 0) + int(mapped["seen"])
            result["release_sources"] = mapped["sources"]
        result["new_chapter_ids"] = list(dict.fromkeys(found_new))
        if "mapped-ranges" in (result.get("reclassified_providers") or []):
            # Files just recognised as the books: the loose chapters they
            # replace go now, not at the next six-hourly pass.
            try:
                await self.service.retire_redundant_chapter_files(manga_id)
            except Exception as exc:  # noqa: BLE001 - the pass will retry
                logger.info("Could not retire chapters after a range repair: %s", exc)
        result["unit_strategy"] = await self._apply_unit_strategy(manga_id)
        queued = 0
        if watched:
            queued = await self.queue_missing(manga_id, result["new_chapter_ids"])
            self._unqueued_new.pop(manga_id, None)
        pages_counted = await self.service.backfill_page_counts(manga_id)
        self.database.record_monitor_result(manga_id)
        return {
            "manga_id": manga_id,
            "language": manga["preferred_language"],
            "seen": result["seen"],
            "new": len(result["new_chapter_ids"]),
            "queued": queued,
            "pages_counted": pages_counted,
            "baseline": not was_initialized,
        }

    async def _queue_stranded(self, manga_id: str) -> int:
        """Queue what a failed refresh had already found new."""

        found = self._unqueued_new.get(manga_id)
        if not found:
            return 0
        try:
            queued = await self.queue_missing(manga_id, found)
        except Exception as exc:  # noqa: BLE001 - the next refresh retries
            logger.info("Could not queue new chapters of %s: %s", manga_id, exc)
            return 0
        self._unqueued_new.pop(manga_id, None)
        return queued

    async def configure_monitor_mode(self, manga_id: str, mode: str) -> dict[str, Any]:
        selected = normalize_monitor_mode(mode)
        # Monitoring a finished work, or one with no source yet, costs one
        # discovery pass that finds nothing: the stored reason explains why
        # nothing new is expected, but the operator's choice is honoured.
        self.database.configure_monitor_mode(manga_id, selected)
        queued = 0
        if selected in BACKLOG_MONITOR_MODES:
            queued = await self.queue_missing(manga_id)
        updated = self.database.get_manga(manga_id)
        updated["queued"] = queued
        return updated

    async def queue_missing(
        self, manga_id: str, chapter_ids: list[str] | None = None
    ) -> int:
        queued = 0
        jobs = await self.service.create_missing_download_jobs(manga_id, chapter_ids)
        for job in jobs:
            if job["status"] == "queued":
                await self.worker.enqueue(job["id"])
                queued += 1
        return queued

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.settings.monitor_enabled,
            "interval_seconds": self.settings.monitor_interval_seconds,
            "running": self.task is not None and not self.task.done(),
            "last_cycle_at": self.last_cycle_at,
            "last_cycle_checked": self.last_cycle_checked,
            "last_cycle_deferred": self.last_cycle_deferred,
            "last_cycle_error": self.last_cycle_error,
            "suwayomi_catalogue": self.suwayomi_catalogue_status,
            "wanted_search": {
                "enabled": self.settings.wanted_search_enabled,
                "interval_seconds": self.settings.wanted_search_interval_seconds,
                "last_search_at": self.last_wanted_search_at,
                "next_search_at": self._next_wanted_search_at(),
                "last_result": self.last_wanted_search_result,
                "running": self._wanted_search_task is not None
                and not self._wanted_search_task.done(),
                "started_at": self.wanted_started_at,
                "current_manga_id": self.wanted_current_manga_id,
                "progress": dict(self.wanted_progress),
                "last_error": self.last_wanted_search_error,
            },
        }
