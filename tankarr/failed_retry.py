"""Replace a failed download at once, instead of at the next Wanted pass.

A release that proves bad is blocklisted, and its slot is Wanted again. This
reads the failures from the slot history and searches for those slots only.
Failures of this host or of a client are not answered here: the next release
would meet the same full disk.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from tankarr.chapter_mapping import canonical_number
from tankarr.database import Database
from tankarr.service import RecoveryBlocked
from tankarr.slot_history import hinted_volumes, latest_event, release_failures

if TYPE_CHECKING:
    from tankarr.monitor import ReleaseMonitor

logger = logging.getLogger(__name__)

STATE_SETTING = "__runtime_failed_retry"
CHECK_SECONDS = 30.0
#: Releases that may fail for one slot in a day before it is left to the
#: Wanted search, which backs off.
MAX_FAILURES_PER_DAY = 3


class FailedRetry:
    """Searches for the replacement; off until the operator enables it."""

    def __init__(self, database: Database, monitor: ReleaseMonitor):
        self.database = database
        self.monitor = monitor
        self.task: asyncio.Task | None = None

    async def start(self) -> None:
        settings = self.monitor.settings
        if (
            settings.failed_download_retry_enabled
            and settings.monitor_enabled
            and self.task is None
        ):
            self.task = asyncio.create_task(self._run(), name="tankarr-failed-retry")

    async def stop(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            try:
                if not self._state():
                    # Failures from before it was enabled belong to the Wanted
                    # search.
                    self._save({"last": latest_event(self.database)})
                await self.run_once()
            except Exception:  # noqa: BLE001 - one bad pass must not end the task
                logger.exception("Could not replace failed downloads; trying again")
            await asyncio.sleep(CHECK_SECONDS)

    def _state(self) -> dict[str, Any]:
        try:
            stored = self.database.get_setting_overrides().get(STATE_SETTING)
            state = json.loads(stored) if stored else {}
            return state if isinstance(state, dict) and "last" in state else {}
        except (TypeError, ValueError):
            return {}

    def _save(self, state: dict[str, Any]) -> None:
        self.database.save_setting(STATE_SETTING, json.dumps(state))

    async def run_once(self) -> int:
        """Search for the slots of new failures; returns how many."""

        state = self._state() or {"last": latest_event(self.database)}
        failures = release_failures(self.database, after=int(state["last"]))
        searched = 0
        for failure in failures:
            manga_id = str(failure["manga_id"])
            if manga_id in self.monitor.hunting:
                break  # a search of this series is running: answer this later
            try:
                searched += await self._replace(manga_id, failure)
            except RecoveryBlocked:
                break  # nothing may be written now; the failure stays pending
            except Exception as exc:  # noqa: BLE001 - the Wanted search covers it
                logger.warning(
                    "Could not search a replacement for %s: %s",
                    failure["release_title"],
                    type(exc).__name__,
                )
            state["last"] = int(failure["id"])
            self._save(state)
        return searched

    async def _replace(self, manga_id: str, failure: dict[str, Any]) -> int:
        self.monitor.service.assert_mutations_allowed()
        wanted = await asyncio.to_thread(self.monitor.series_wanted, manga_id)
        since = datetime.now(UTC) - timedelta(days=1)

        def may_retry(**slot: str) -> bool:
            failed = release_failures(
                self.database, manga_id=manga_id, since=since, **slot
            )
            return len(failed) < MAX_FAILURES_PER_DAY

        if failure["chapter"]:
            number = canonical_number(failure["chapter"])
            chapters = [
                item
                for item in wanted.chapters
                if canonical_number(item) == number and may_retry(chapter=item)
            ]
            volumes: list[int] = []
        else:
            chapters = []
            volumes = [
                item
                for item in sorted(
                    wanted.volumes.intersection(hinted_volumes(failure["volume"]))
                )
                if may_retry(volume=str(item))
            ]
        if not chapters and not volumes:
            return 0
        logger.info("Searching a replacement for %s", failure["release_title"])
        await self.monitor.search_slots(manga_id, volumes=volumes, chapters=chapters)
        return len(chapters) + len(volumes)


__all__ = ["FailedRetry"]
