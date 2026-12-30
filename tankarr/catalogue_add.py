"""The one way a catalogue work joins the library.

Add New, an approved request, an import list and the adoption of existing files
all add a work here. The series, what was chosen for it, the requests it
answers and the note that its first search is still due (``series_setup``) are
written in one transaction. Whatever interrupts Tankarr afterwards, the work is
there once, and the start-up picks up the searches that did not finish. While
the catalogue is down, the search waits for it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from itertools import count
from typing import TYPE_CHECKING, Any

from tankarr.catalogue import comic_id
from tankarr.failures import SourceUnreachable
from tankarr.metadata.comicvine import original_language
from tankarr.metadata.correlations import normalize_correlation
from tankarr.monitoring import BACKLOG_MONITOR_MODES

if TYPE_CHECKING:
    from tankarr.authors import AuthorRegistry
    from tankarr.database import Database
    from tankarr.requests import RequestStore
    from tankarr.service import TankarrService

logger = logging.getLogger(__name__)

SERIES_SETUP_TABLE = """
-- A series whose first source discovery and search did not finish yet.
CREATE TABLE IF NOT EXISTS series_setup (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    -- The catalogue identity to pin first; null when the series has one.
    catalogue_id TEXT,
    monitor_new INTEGER NOT NULL,
    search INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
"""

#: How long a series waits for a catalogue that is down; the last one repeats.
RETRY_SECONDS = (30.0, 60.0, 300.0, 1800.0)

#: Runs the discovery and the first search of one ``series_setup`` row, or
#: raises ``SourceUnreachable`` before it does any of it.
Setup = Callable[[dict[str, Any]], Awaitable[None]]


class CatalogueAdds:
    def __init__(
        self,
        service: TankarrService,
        requests: RequestStore,
        authors: AuthorRegistry,
        *,
        refresh_authors: Callable[[list[str]], None],
        set_up: Setup,
        tasks: set[asyncio.Task],
    ) -> None:
        self.service = service
        self.database: Database = service.database
        self.requests = requests
        self.authors = authors
        self.refresh_authors = refresh_authors
        self.set_up = set_up
        #: Cancelled at shutdown, which leaves their rows for the next start.
        self.tasks = tasks
        #: One set-up of a series at a time.
        self._locks: dict[str, asyncio.Lock] = {}

    async def add(
        self,
        record: dict[str, Any],
        language: str,
        monitor_mode: str,
        *,
        series_unit: str = "automatic",
        search_now: bool = False,
        library_root: str | None = None,
        quality_profile_id: int | None = None,
        volumes: Iterable[int] = (),
        settle: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Add a work and start its set-up in the background.

        ``volumes`` are followed one by one, whatever the monitor mode says.
        ``settle`` answers requests inside the transaction and may raise to
        undo it all; without one every open request for the work is answered.
        """

        catalogue_id = str(record["external_id"])
        volumes = tuple(volumes)

        def together(manga_id: str) -> None:
            if quality_profile_id is not None:
                self.database.update_manga(
                    manga_id, {"quality_profile_id": quality_profile_id}
                )
            self.follow(manga_id, volumes)
            self.note_setup(
                manga_id,
                catalogue_id=catalogue_id,
                monitor_new=monitor_mode in BACKLOG_MONITOR_MODES,
                search=search_now
                and (bool(volumes) or monitor_mode in BACKLOG_MONITOR_MODES),
            )
            if settle is None:
                self.requests.settle(manga_id, catalogue_id)
            else:
                settle(manga_id)

        manga = await self.service.add_catalogue_series(
            record,
            language,
            monitor_mode,
            series_unit=series_unit,
            library_root=library_root,
            together=together,
        )
        manga_id = str(manga["id"])
        self.refresh_authors(self.authors.register_catalogue_series(manga_id, record))
        self.start([manga_id])
        return manga

    async def add_comic(
        self,
        run: Mapping[str, Any],
        title: str,
        language: str,
        monitor_mode: str,
        *,
        library_root: str | None = None,
        quality_profile_id: int | None = None,
        settle: Callable[[str], None],
    ) -> dict[str, Any]:
        """Add a requested Comic Vine run, as Add New does by hand.

        The run is pinned in the same transaction: it is known as this series
        even while Comic Vine is down. Its set-up reads the list of issues.
        """

        run_id = str(run["external_id"])
        wanted = monitor_mode in BACKLOG_MONITOR_MODES
        # With other numbering the list of issues comes first; the set-up
        # turns the monitoring on when Comic Vine has one.
        start = monitor_mode if run["numbered_from_one"] or not wanted else "none"

        def together(manga_id: str) -> None:
            self.database.replace_manual_metadata_correlations(
                manga_id, {"comicvine": normalize_correlation("comicvine", run_id)}
            )
            if quality_profile_id is not None:
                self.database.update_manga(
                    manga_id, {"quality_profile_id": quality_profile_id}
                )
            self.note_setup(
                manga_id,
                catalogue_id=comic_id(run_id),
                monitor_new=wanted,
                search=wanted,
            )
            settle(manga_id)

        manga = await self.service.add_manual_series(
            {
                "title": title,
                "year": run["year"],
                "work_type": "Comic",
                "original_language": original_language(run["publisher"]),
                "expected_unit": "issues",
                "expected_book_count": run["chapter_count"],
                "description": run["description"],
            },
            language,
            start,
            library_root=library_root,
            together=together,
        )
        self.start([str(manga["id"])])
        return manga

    def follow(self, manga_id: str, volumes: Iterable[int]) -> None:
        for volume in volumes:
            self.database.set_volume_monitor_override(manga_id, volume, "monitored")

    def note_setup(
        self,
        manga_id: str,
        *,
        catalogue_id: str | None = None,
        monitor_new: bool,
        search: bool,
    ) -> None:
        from tankarr.database import utc_now

        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO series_setup
                    (manga_id, catalogue_id, monitor_new, search, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(manga_id) DO UPDATE SET
                    catalogue_id=COALESCE(excluded.catalogue_id, catalogue_id),
                    monitor_new=MAX(excluded.monitor_new, monitor_new),
                    search=MAX(excluded.search, search),
                    created_at=excluded.created_at
                """,
                (manga_id, catalogue_id, int(monitor_new), int(search), utc_now()),
            )

    def stop_monitoring(self, manga_id: str) -> None:
        """A person turned monitoring off before the set-up was done."""

        with self.database.connect() as connection:
            connection.execute(
                "UPDATE series_setup SET monitor_new=0 WHERE manga_id=?", (manga_id,)
            )

    def stopped(self, manga_id: str) -> bool:
        """Whether that happened to the set-up now under way."""

        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT monitor_new FROM series_setup WHERE manga_id=?", (manga_id,)
            ).fetchone()
        return row is not None and not row["monitor_new"]

    def start(self, manga_ids: list[str] | None = None) -> None:
        """Set up these series in the background, one after another; without
        ids, every series an earlier run of Tankarr left unfinished."""

        if self.service.settings.restored_safe_mode:
            return
        task = asyncio.create_task(self._run(manga_ids), name="tankarr-series-setup")
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _run(self, manga_ids: list[str] | None) -> None:
        if manga_ids is None:
            with self.database.connect() as connection:
                rows = connection.execute(
                    "SELECT manga_id FROM series_setup ORDER BY created_at"
                ).fetchall()
            manga_ids = [str(row["manga_id"]) for row in rows]
        for attempt in count():
            manga_ids = [
                manga_id for manga_id in manga_ids if not await self._finish(manga_id)
            ]
            if not manga_ids:
                return
            await asyncio.sleep(RETRY_SECONDS[min(attempt, len(RETRY_SECONDS) - 1)])

    async def _finish(self, manga_id: str) -> bool:
        """Carry out the row of a series, if it has one. False: try it later."""

        async with self._locks.setdefault(manga_id, asyncio.Lock()):
            with self.database.connect() as connection:
                row = connection.execute(
                    "SELECT * FROM series_setup WHERE manga_id=?", (manga_id,)
                ).fetchone()
            if row is None:
                return True
            try:
                await self.set_up(dict(row))
            except SourceUnreachable as exc:
                logger.info("The first search of %s waits: %s", manga_id, exc)
                return False
            except Exception:  # noqa: BLE001 - the periodic passes repeat it
                logger.warning("Setting up series %s failed", manga_id, exc_info=True)
            with self.database.connect() as connection:
                # A request approved meanwhile renewed the row and runs again.
                connection.execute(
                    "DELETE FROM series_setup WHERE manga_id=? AND created_at=?",
                    (manga_id, row["created_at"]),
                )
            return True
