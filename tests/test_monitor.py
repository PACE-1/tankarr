from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tankarr.config import Settings
from tankarr.database import Database
from tankarr.monitor import ReleaseMonitor


def chapter(chapter_id: str, number: str) -> dict:
    return {
        "id": chapter_id,
        "chapter": number,
        "volume": "1",
        "title": f"Chapter {number}",
        "language": "en",
        "provider": "mangadex",
        "groups": ["Test Group"],
        "publish_at": "2026-01-01T00:00:00Z",
        "source_url": f"https://example.test/{chapter_id}",
        "pages": 20,
        "version": 1,
    }


class FakeService:
    def __init__(self, database: Database, batches: list[list[dict]]):
        self.database = database
        self.batches = iter(batches)
        self.manual_downloads: list[tuple[str, bool]] = []

    def assert_mutations_allowed(self) -> None:
        return None

    def can_download_release(self, row: dict) -> bool:
        return row.get("provider") != "prowlarr"

    async def backfill_page_counts(self, manga_id: str, limit: int = 60) -> int:
        return 0

    def list_wanted(self) -> list[dict]:
        entries = []
        for manga in self.database.list_manga():
            chapters = self.database.preferred_missing_releases(manga["id"])
            if chapters:
                entries.append({"manga": manga, "chapters": chapters})
        return entries

    async def refresh_manga(self, manga_id: str, language: str) -> dict:
        result = self.database.upsert_chapters(manga_id, next(self.batches))
        return {
            "manga_id": manga_id,
            "language": language,
            "monitor_mode_before": self.database.get_manga(manga_id)["monitor_mode"],
            **result,
        }

    async def create_missing_download_jobs(
        self, manga_id: str, chapter_ids: list[str] | None = None
    ) -> list[dict]:
        manga = self.database.get_manga(manga_id)
        return [
            self.database.create_job(manga_id, item["id"], manga["preferred_language"])
            for item in self.database.preferred_download_candidates(
                manga_id, chapter_ids
            )
        ]

    async def create_manual_download_job(
        self, chapter_id: str, *, replace: bool = False, origin: str = "manual"
    ) -> dict:
        self.manual_downloads.append((chapter_id, replace))
        return {
            "id": 1,
            "status": "queued",
            "chapter_id": chapter_id,
            "replace": replace,
        }

    async def audit_library_page_quality(self, *, limit: int | None = None) -> dict:
        return {"measured": 0, "degraded": []}

    async def recover_degraded_chapters(
        self, manga_id: str, *, limit: int = 25
    ) -> dict:
        return {"requeued": [], "kept": []}


class RecordingWorker:
    def __init__(self):
        self.enqueued: list[int] = []

    async def enqueue(self, job_id: int) -> None:
        self.enqueued.append(job_id)


@pytest.mark.asyncio
async def test_auto_download_queues_only_releases_after_baseline(tmp_path: Path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-1",
            "title": "Example",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
        },
        "en",
        "future",
    )
    worker = RecordingWorker()
    service = FakeService(
        database,
        [
            [chapter("chapter-1", "1")],
            [chapter("chapter-1", "1"), chapter("chapter-2", "2")],
            [chapter("chapter-1", "1"), chapter("chapter-2", "2")],
        ],
    )
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library"),
        database,
        service,  # type: ignore[arg-type]
        worker,  # type: ignore[arg-type]
    )

    baseline = await monitor.refresh_one("manga-1")
    assert baseline["baseline"] is True
    assert baseline["new"] == 1
    assert baseline["queued"] == 0

    new_release = await monitor.refresh_one("manga-1")
    assert new_release["baseline"] is False
    assert new_release["new"] == 1
    assert new_release["queued"] == 1
    assert len(worker.enqueued) == 1
    assert database.list_jobs()[0]["chapter_id"] == "chapter-2"

    unchanged = await monitor.refresh_one("manga-1")
    assert unchanged["new"] == 0
    assert unchanged["queued"] == 0
    assert len(worker.enqueued) == 1


@pytest.mark.asyncio
async def test_all_mode_queues_one_preferred_release_per_existing_chapter(
    tmp_path: Path,
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-1",
            "title": "Example",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
            "status": "ongoing",
        },
        "en",
        "none",
    )
    older = chapter("chapter-1-v1", "1")
    preferred = {**chapter("chapter-1-v2", "1"), "version": 2}
    database.upsert_chapters("manga-1", [older, preferred, chapter("chapter-2", "2")])
    worker = RecordingWorker()
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library"),
        database,
        FakeService(database, []),  # type: ignore[arg-type]
        worker,  # type: ignore[arg-type]
    )

    configured = await monitor.configure_monitor_mode("manga-1", "all")

    assert configured["monitor_mode"] == "all"
    assert configured["queued"] == 2
    assert {job["chapter_id"] for job in database.list_jobs()} == {
        "chapter-1-v2",
        "chapter-2",
    }


@pytest.mark.asyncio
async def test_manual_wanted_recovery_queues_missing_releases_once(tmp_path: Path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-1",
            "title": "Example",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
        },
        "en",
        "all",
    )
    database.upsert_chapters("manga-1", [chapter("chapter-1", "1")])
    worker = RecordingWorker()
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library"),
        database,
        FakeService(database, []),  # type: ignore[arg-type]
        worker,  # type: ignore[arg-type]
    )

    result = await monitor.search_wanted(trigger="manual")
    repeated = await monitor.search_wanted(trigger="manual")

    assert result == {
        "trigger": "manual",
        "series": 1,
        "skipped_not_due": 0,
        "missing": 1,
        "discovered": 0,
        "searched": 0,
        "queued": 1,
        "upgraded": 0,
        "quality": {
            "measured": 0,
            "degraded": 0,
            "replaced": 0,
            "kept": 0,
            "enabled": True,
        },
        "errors": [],
    }
    assert repeated["missing"] == 1
    assert repeated["queued"] == 0
    assert worker.enqueued == [database.list_jobs()[0]["id"]]
    assert monitor.status()["wanted_search"]["last_result"] == repeated


@pytest.mark.asyncio
async def test_one_series_can_be_searched_on_its_own(tmp_path: Path):
    # A series added minutes ago must not wait for the six-hourly pass to
    # learn what is obtainable: the same ladder runs for it alone.
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-1",
            "title": "Solo",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
        },
        "en",
        "all",
    )
    database.upsert_chapters("manga-1", [chapter("chapter-1", "1")])
    worker = RecordingWorker()
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library"),
        database,
        FakeService(database, []),  # type: ignore[arg-type]
        worker,  # type: ignore[arg-type]
    )

    result = await monitor.search_wanted_series("manga-1", trigger="add")
    unknown = await monitor.search_wanted_series("manga-9", trigger="add")

    assert result == {
        "trigger": "add",
        "manga_id": "manga-1",
        "missing": 1,
        "queued": 1,
        "searched": 0,
    }
    assert unknown == {"trigger": "add", "manga_id": "manga-9", "missing": 0}
    assert worker.enqueued == [database.list_jobs()[0]["id"]]


@pytest.mark.asyncio
async def test_concurrent_wanted_recovery_joins_the_inflight_pass(tmp_path: Path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-1",
            "title": "Example",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
        },
        "en",
        "all",
    )
    database.upsert_chapters("manga-1", [chapter("chapter-1", "1")])
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library"),
        database,
        FakeService(database, []),  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def controlled_queue_missing(_manga_id: str) -> int:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return 1

    monitor.queue_missing = controlled_queue_missing  # type: ignore[method-assign]
    scheduled = asyncio.create_task(monitor.search_wanted(trigger="scheduled"))
    await started.wait()
    manual = asyncio.create_task(monitor.search_wanted(trigger="manual"))
    await asyncio.sleep(0)

    assert calls == 1
    release.set()
    scheduled_result, manual_result = await asyncio.gather(scheduled, manual)

    assert calls == 1
    assert manual_result == scheduled_result
    assert scheduled_result["trigger"] == "scheduled"


@pytest.mark.asyncio
async def test_wanted_recovery_schedule_survives_monitor_restart(tmp_path: Path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-1",
            "title": "Example",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
        },
        "en",
        "all",
    )
    database.upsert_chapters("manga-1", [chapter("chapter-1", "1")])
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        wanted_search_interval_seconds=3600,
    )
    first = ReleaseMonitor(
        settings,
        database,
        FakeService(database, []),  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    result = await first.search_wanted(trigger="scheduled")

    restarted = ReleaseMonitor(
        settings,
        database,
        FakeService(database, []),  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )

    assert restarted._wanted_search_due() is False
    assert restarted.status()["wanted_search"]["last_result"] == result
    assert restarted.status()["wanted_search"]["last_search_at"] is not None


@pytest.mark.asyncio
async def test_monitor_runs_wanted_recovery_only_when_schedule_is_due(
    tmp_path: Path,
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "local-1",
            "provider": "local",
            "title": "Local Example",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
        },
        "en",
        "all",
    )
    database.upsert_chapters("local-1", [chapter("chapter-1", "1")])
    worker = RecordingWorker()
    monitor = ReleaseMonitor(
        Settings(
            data_dir=tmp_path / "data",
            library_dir=tmp_path / "library",
            wanted_search_enabled=True,
            wanted_search_interval_seconds=3600,
        ),
        database,
        FakeService(database, []),  # type: ignore[arg-type]
        worker,  # type: ignore[arg-type]
    )

    first = await monitor.run_cycle()
    immediate = await monitor.run_cycle()

    assert first["checked"] == 0
    assert first["queued"] == 1
    assert first["wanted_search"]["trigger"] == "scheduled"
    assert immediate["queued"] == 0
    assert immediate["wanted_search"] is None


@pytest.mark.asyncio
async def test_future_modes_are_allowed_on_a_finished_work(
    tmp_path: Path,
):
    """The stored reason explains that nothing new is expected; it does not
    override an explicit operator choice. Monitoring a finished work costs one
    discovery pass that finds nothing."""

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-1",
            "title": "Finished",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
            "status": "completed",
            "last_chapter": "1",
        },
        "en",
        "none",
    )
    database.set_future_monitoring_capability(
        "manga-1", allowed=False, reason="Translation reached final chapter 1."
    )
    worker = RecordingWorker()
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library"),
        database,
        FakeService(database, []),  # type: ignore[arg-type]
        worker,  # type: ignore[arg-type]
    )

    configured = await monitor.configure_monitor_mode("manga-1", "future")
    assert configured["monitor_mode"] == "future"
    assert configured["future_monitoring_allowed"] == 0
    assert "final chapter" in configured["future_monitoring_reason"]

    configured = await monitor.configure_monitor_mode("manga-1", "existing")
    assert configured["monitor_mode"] == "existing"


@pytest.mark.asyncio
async def test_preferred_source_upgrade_leaves_a_failing_source_alone(tmp_path: Path):
    """Replacing a file that works with one that cannot be fetched is not an
    upgrade: the preferred release is skipped while its source is blocked or
    no longer trusted, and the library keeps what it has."""

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-1",
            "title": "Example",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
            "monitored": True,
        },
        "en",
        "all",
    )
    database.upsert_chapters(
        "manga-1",
        [
            {
                "id": "scan-1",
                "manga_id": "manga-1",
                "volume": None,
                "chapter": "1",
                "title": "Chapter 1",
                "language": "en",
                "provider": "suwayomi",
                "source_key": "suwayomi:scan",
                "source_name": "Scanlator",
                "source_url": "https://scans.test/1",
                "groups": [],
                "publish_at": None,
                "pages": 20,
            },
            {
                "id": "official-1",
                "manga_id": "manga-1",
                "volume": None,
                "chapter": "1",
                "title": "Chapter 1",
                "language": "en",
                "provider": "suwayomi",
                "source_key": "suwayomi:official",
                "source_name": "Official",
                "source_url": "https://tapas.io/episode/1",
                "groups": [],
                "publish_at": None,
                "pages": 20,
            },
        ],
    )
    database.mark_chapter_downloaded("scan-1", tmp_path / "scan-1.cbz")
    for _ in range(database.SOURCE_DEMOTION_FAILURES):
        database.record_source_failure("manga-1", "suwayomi:official", reason="500")

    from tankarr.source_ranking import SourceRanking
    from tankarr.source_upgrade import preferred_source_upgrades

    chapters = database.list_chapters("manga-1", "en")
    hosts = frozenset({"tapas.io"})
    ranking = SourceRanking(backfill=("suwayomi:official", "suwayomi:scan"))
    assert [
        item["id"] for item in preferred_source_upgrades(chapters, ranking, hosts)
    ] == ["official-1"]

    demoted = database.demoted_sources("manga-1")
    from tankarr.source_ranking import release_source_keys

    remaining = [
        item
        for item in preferred_source_upgrades(chapters, ranking, hosts)
        if not (set(release_source_keys(item)) & demoted)
    ]
    assert remaining == []


class FakeProwlarr:
    enabled = True
    configured = True


class FakeTorrents:
    def __init__(self) -> None:
        self.prowlarr = FakeProwlarr()


@pytest.mark.asyncio
async def test_book_offers_are_probed_for_running_works_too(
    tmp_path: Path, monkeypatch
):
    """A series reaches Wanted because its unit cannot complete it, so the
    other unit is always worth probing — waiting for the work to end means
    the choice can never move to books while it still publishes."""

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = FakeService(database, [])
    service.settings = settings  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    monitor.torrents = FakeTorrents()  # type: ignore[assignment]

    probed: list[str] = []

    async def fake_probe_offers(
        torrents, *, manga, publisher, single_volume, **_kwargs
    ):
        probed.append(str(manga["id"]))
        return []

    import tankarr.volume_hunt as volume_hunt

    monkeypatch.setattr(volume_hunt, "probe_offers", fake_probe_offers)

    for index, status in enumerate(("ongoing", "ended")):
        database.upsert_manga(
            {
                "id": f"m{index}",
                "title": f"Series {index}",
                "description": "",
                "cover_url": None,
                "authors": [],
                "original_language": "ja",
                "status": status,
            },
            "en",
            "all",
        )

    entries = [
        {"manga": database.get_manga("m0"), "chapters": [{"chapter": "5"}]},
        {"manga": database.get_manga("m1"), "chapters": [{"chapter": "9"}]},
    ]
    assert await monitor.probe_book_offers(entries) == 2
    # The running work is probed as well: only the mapped unit, not the
    # publication status, decides whether books are worth asking about.
    assert probed == ["m0", "m1"]

    # An Archive-only installation can still discover book offers.
    monitor.torrents.prowlarr.enabled = False
    monitor.torrents.direct_available = True
    assert await monitor.probe_book_offers(entries) == 2
    assert probed == ["m0", "m1", "m0", "m1"]


@pytest.mark.asyncio
async def test_volumes_series_are_left_to_the_hunt(tmp_path: Path, monkeypatch):
    """A series already followed as books records its offers through the
    hunt itself, so probing it again would duplicate the indexer queries."""

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = FakeService(database, [])
    service.settings = settings  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    monitor.torrents = FakeTorrents()  # type: ignore[assignment]

    probed: list[str] = []

    async def fake_probe_offers(
        torrents, *, manga, publisher, single_volume, **_kwargs
    ):
        probed.append(str(manga["id"]))
        return []

    import tankarr.volume_hunt as volume_hunt

    monkeypatch.setattr(volume_hunt, "probe_offers", fake_probe_offers)

    database.upsert_manga(
        {
            "id": "books",
            "title": "Books Series",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
            "status": "ended",
        },
        "en",
        "all",
    )
    entries = [
        {
            "manga": database.get_manga("books"),
            "chapters": [{"volume": "3", "chapter": None}],
        }
    ]
    assert await monitor.probe_book_offers(entries) == 0
    assert probed == []


class SearchingTorrents(FakeTorrents):
    def __init__(self, results: list[dict]) -> None:
        super().__init__()
        self.results = results
        self.queries: list[str] = []

    async def search(self, manga_id: str, query: str, **_kwargs) -> dict:
        self.queries.append(query)
        return {"results": self.results}


def seed_orphan(database: Database, manga_id: str = "orphan") -> None:
    database.upsert_manga(
        {
            "id": manga_id,
            "provider": "catalogue",
            "title": "Orphan Work",
            "description": "",
            "cover_url": None,
            "authors": [],
            "available_languages": ["en"],
        },
        "en",
        "all",
    )


@pytest.mark.asyncio
async def test_indexer_offer_without_download_provider_never_looks_queued(
    tmp_path: Path,
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database)
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = FakeService(database, [])
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    monitor.torrents = FakeTorrents()  # type: ignore[assignment]
    entry = {
        "manga": {"id": "orphan", "title": "Orphan Work"},
        "chapters": [
            {"id": "old-indexer-offer", "provider": "prowlarr", "volume": "1"}
        ],
    }

    result = await monitor.recover_wanted_slots(
        entry,
        {"searched_volumes": ["1"], "needs_review": [{"title": "other work"}]},
    )

    assert result == {"grabbed": 0, "searched": 0}
    attempts = database.wanted_attempts("orphan")["volume:1"]
    assert {item["channel"]: item["outcome"] for item in attempts} == {
        "sources": "not_offered",
        "indexer_book": "ambiguous",
    }


@pytest.mark.asyncio
async def test_a_series_without_sources_gets_a_verdict_and_never_a_grab(
    tmp_path: Path,
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database)
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = FakeService(database, [])
    service.settings = settings  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    torrents = SearchingTorrents(
        [{"id": "t1", "title": "Orphan Work v01-v03", "provider": "prowlarr"}]
    )
    monitor.torrents = torrents  # type: ignore[assignment]
    entry = {
        "manga": {"id": "orphan", "title": "Orphan Work"},
        "chapters": [],
        "no_sources": True,
    }

    result = await monitor.recover_wanted_slots(entry, None)

    assert result == {"grabbed": 0, "searched": 1}
    assert torrents.queries and all("Orphan Work" in q for q in torrents.queries)
    ledger = {
        item["channel"]: item for item in database.wanted_attempts("orphan")["series"]
    }
    assert ledger["sources"]["outcome"] == "not_offered"
    assert ledger["indexer_book"]["outcome"] == "ambiguous"
    assert service.manual_downloads == []

    # Answered this week: the next pass does not spend a search on it.
    again = await monitor.recover_wanted_slots(entry, None)
    assert again == {"grabbed": 0, "searched": 0}

    monitor.torrents = SearchingTorrents([])  # type: ignore[assignment]
    database.forget_wanted_attempts("orphan", ["series"])
    await monitor.recover_wanted_slots(entry, None)
    ledger = {
        item["channel"]: item for item in database.wanted_attempts("orphan")["series"]
    }
    assert ledger["indexer_book"]["outcome"] == "not_offered"


class DecidingService(FakeService):
    def __init__(self, database: Database, entries: list[dict]) -> None:
        super().__init__(database, [])
        self.entries = entries
        self.sent: list[tuple[str, str]] = []
        service = self

        class Notifier:
            async def decision_needed(self, summary: str, detail: str) -> bool:
                service.sent.append((summary, detail))
                return True

        self.notifier = Notifier()

    def list_wanted(self) -> list[dict]:
        return self.entries


def wanted_row(chapter: str, recovery: dict) -> dict:
    return {
        "id": f"c{chapter}",
        "chapter": chapter,
        "volume": None,
        "slot_key": f"chapter:{chapter}",
        "recovery": recovery,
    }


@pytest.mark.asyncio
async def test_the_operator_is_told_once_about_each_slot_nobody_can_fill(
    tmp_path: Path,
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    exhausted = {"verdict": "exhausted", "summary": "", "channels": []}
    unsearched = {"verdict": "unsearched", "summary": "", "channels": []}
    entries = [
        {
            "manga": {"id": "m1", "title": "Galaxy Express 999"},
            "chapters": [wanted_row("82", exhausted), wanted_row("83", unsearched)],
        },
        {
            "manga": {"id": "m2", "title": "Orphan"},
            "chapters": [],
            "no_sources": True,
            "recovery": exhausted,
        },
    ]
    service = DecidingService(database, entries)
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )

    await monitor._notify_decisions()
    assert len(service.sent) == 1
    summary, detail = service.sent[0]
    assert "2 not obtainable" in summary
    assert "Galaxy Express 999 c82" in detail
    assert "Orphan (no source lists it)" in detail
    assert "c83" not in detail

    # Nothing new: silence.
    await monitor._notify_decisions()
    assert len(service.sent) == 1

    # A new verdict is told; the old one is not repeated.
    entries[0]["chapters"][1]["recovery"] = exhausted
    await monitor._notify_decisions()
    assert len(service.sent) == 2
    assert "c83" in service.sent[1][1]
    assert "c82" not in service.sent[1][1]

    settings.ntfy_on_decision_needed = False
    entries[0]["chapters"].append(wanted_row("84", exhausted))
    await monitor._notify_decisions()
    assert len(service.sent) == 2


@pytest.mark.asyncio
async def test_every_series_is_hunted_by_book_for_the_chapters_no_source_offers(
    tmp_path: Path, monkeypatch
):
    """A series followed by chapter is still asked by book: a chapter no
    source offers may sit inside a volume an indexer or the archive holds.
    The map names the book when it can; without one, every book not on disk
    is a candidate."""

    import tankarr.volume_hunt as volume_hunt
    from tankarr.chapter_map import entries_from_releases

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database, "gaps")
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = FakeService(database, [])
    service.settings = settings  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    monitor.torrents = FakeTorrents()  # type: ignore[assignment]
    monkeypatch.setattr(
        database, "get_series_metadata", lambda manga_id: {"data": {"volume_count": 3}}
    )
    asked: list[list[int]] = []

    async def fake_hunt(
        torrents,
        *,
        manga,
        missing_volumes,
        publisher,
        single_volume=False,
        volume_count=None,
        creators=(),
        max_book_queries=0,
        by_hand=False,
    ):
        asked.append(list(missing_volumes))
        return {"grabbed": [], "errors": []}

    monkeypatch.setattr(volume_hunt, "hunt_volumes", fake_hunt)
    entry = {
        "manga": {"id": "gaps", "title": "Orphan Work"},
        "chapters": [
            {"id": f"expected-{n}", "chapter": str(n), "volume": None, "expected": True}
            for n in (3, 4, 5)
        ],
    }

    await monitor._hunt_missing_volumes(entry)
    assert asked == [[1, 2, 3]]  # no map: every book the catalogue counts

    database.replace_chapter_map(
        "gaps",
        "mangaupdates",
        entries_from_releases([{"volume": "2", "chapter": "3-5"}]),
    )
    await monitor._hunt_missing_volumes(entry)
    assert asked[-1] == [1, 2, 3]  # catalogue membership is only a suggestion
    database.replace_chapter_map(
        "gaps",
        "operator",
        entries_from_releases([{"volume": "2", "chapter": "3-5"}]),
    )
    await monitor._hunt_missing_volumes(entry)
    assert asked[-1] == [2]  # confirmed boundaries name the book


@pytest.mark.asyncio
async def test_book_hunt_retries_deleted_import_and_waits_for_pending_pack(
    tmp_path: Path, monkeypatch
):
    import tankarr.volume_hunt as volume_hunt

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database, "books")
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = FakeService(database, [])
    service.settings = settings  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    monitor.torrents = FakeTorrents()  # type: ignore[assignment]
    monkeypatch.setattr(
        database, "get_series_metadata", lambda _id: {"data": {"volume_count": 3}}
    )
    asked = []

    async def fake_hunt(_torrents, **kwargs):
        asked.append(kwargs["missing_volumes"])
        return {"grabbed": [], "errors": []}

    monkeypatch.setattr(volume_hunt, "hunt_volumes", fake_hunt)

    def download(identifier: str, volume: str):
        return database.create_torrent_download(
            "books",
            {
                "id": identifier,
                "provider": "prowlarr",
                "info_hash": identifier * 40,
                "title": f"Orphan Work v{volume}",
                "category": "Books",
                "source_url": f"https://example.test/{identifier}",
                "volume": volume,
            },
        )

    old = download("a", "1")
    database.update_torrent_download(old["id"], status="imported")
    pack = download("b", "2-3")
    database.update_torrent_download(pack["id"], status="completed")
    entry = {
        "manga": {"id": "books", "title": "Orphan Work"},
        "chapters": [
            {"id": f"expected-{n}", "volume": str(n), "chapter": None}
            for n in (1, 2, 3)
        ],
    }

    await monitor._hunt_missing_volumes(entry)
    assert asked == [[1]]

    database.update_torrent_download(pack["id"], status="failed")
    await monitor._hunt_missing_volumes(entry)
    assert asked[-1] == [1, 2, 3]


@pytest.mark.asyncio
async def test_chapters_the_catalogue_counts_but_nobody_numbers_are_hunted_by_book(
    tmp_path: Path, monkeypatch
):
    import tankarr.volume_hunt as volume_hunt

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database, "counted")
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = FakeService(database, [])
    service.settings = settings  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    monitor.torrents = FakeTorrents()  # type: ignore[assignment]
    monkeypatch.setattr(
        database, "get_series_metadata", lambda manga_id: {"data": {"volume_count": 2}}
    )
    asked: list[list[int]] = []

    async def fake_hunt(
        torrents,
        *,
        manga,
        missing_volumes,
        publisher,
        single_volume=False,
        volume_count=None,
        creators=(),
        max_book_queries=0,
        by_hand=False,
    ):
        asked.append(list(missing_volumes))
        return {"grabbed": [], "errors": []}

    monkeypatch.setattr(volume_hunt, "hunt_volumes", fake_hunt)
    entry = {
        "manga": {"id": "counted", "title": "Orphan Work"},
        "chapters": [],
        "unmapped_expected_count": 7,
    }

    await monitor._hunt_missing_volumes(entry)
    assert asked == [[1, 2]]


@pytest.mark.asyncio
async def test_manual_ended_pauses_polling_and_automatic_restores_saved_monitoring(
    tmp_path,
):
    from unittest.mock import AsyncMock

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {"id": "frozen", "title": "Example", "status": "hiatus"}, "en", "all"
    )
    database.update_manga("frozen", {"status_override": "ended"})
    monitor = ReleaseMonitor(
        Settings(
            data_dir=tmp_path,
            library_dir=tmp_path / "library",
            wanted_search_enabled=False,
        ),
        database,
        FakeService(database, []),
        RecordingWorker(),
    )
    monitor.refresh_one = AsyncMock(return_value={"queued": 0})
    assert (await monitor.run_cycle())["checked"] == 0
    monitor.refresh_one.assert_not_awaited()
    database.update_manga("frozen", {"status_override": "automatic"})
    assert database.get_manga("frozen")["monitor_mode"] == "all"
    assert (await monitor.run_cycle())["checked"] == 1
    monitor.refresh_one.assert_awaited_once_with("frozen")


@pytest.mark.asyncio
async def test_manual_ended_excludes_scheduled_wanted_but_allows_manual_recovery(
    tmp_path,
):
    from unittest.mock import AsyncMock

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {"id": "frozen", "title": "Example", "status": "hiatus"}, "en", "all"
    )
    database.upsert_chapters("frozen", [chapter("missing-1", "1")])
    database.update_manga("frozen", {"status_override": "ended"})
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path, library_dir=tmp_path / "library"),
        database,
        FakeService(database, []),
        RecordingWorker(),
    )
    monitor.queue_missing = AsyncMock(return_value=0)
    await monitor.search_wanted(trigger="scheduled")
    monitor.queue_missing.assert_not_awaited()
    await monitor.search_wanted(trigger="manual")
    monitor.queue_missing.assert_awaited_once_with("frozen")


@pytest.mark.asyncio
async def test_a_failed_cycle_does_not_end_the_monitor(tmp_path: Path):
    """One blocked organization or a transient database error used to end
    the monitor task for the life of the process. The loop records the error,
    keeps running and the next cycle succeeds."""

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    # Below the configurable floor on purpose: the test needs several cycles.
    settings = settings.model_copy(update={"monitor_interval_seconds": 0.01})
    service = FakeService(database, [])
    service.settings = settings  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    cycles: list[int] = []

    async def run_cycle(*, include_wanted=True):
        cycles.append(len(cycles))
        if len(cycles) == 1:
            raise RuntimeError("Library organization is blocked")
        return {"checked": 0, "queued": 0, "errors": []}

    monitor.run_cycle = run_cycle  # type: ignore[method-assign]
    await monitor.start()
    try:
        for _ in range(200):
            if len(cycles) >= 3:
                break
            await asyncio.sleep(0.01)
    finally:
        await monitor.stop()
    assert len(cycles) >= 3
    assert monitor.last_cycle_error == "RuntimeError: Library organization is blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_source_recovery_records_queued_only_when_a_job_exists(
    tmp_path: Path, queued: bool
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database)
    database.upsert_chapters("orphan", [chapter("source-chapter", "1")])
    service = FakeService(database, [])
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library"),
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    # Wanted was captured before queue_missing attempted acquisition.
    entry = service.list_wanted()[0]
    if queued:
        await monitor.queue_missing("orphan")

    await monitor.recover_wanted_slots(entry)

    sources = next(
        item
        for item in database.wanted_attempts("orphan")["chapter:1"]
        if item["channel"] == "sources"
    )
    assert sources["outcome"] == ("queued" if queued else "unavailable")
    assert bool(database.list_jobs()) is queued


@pytest.mark.asyncio
@pytest.mark.parametrize("still_active", [False, True])
async def test_source_recovery_rechecks_a_previously_queued_slot(
    tmp_path, still_active
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database)
    database.upsert_chapters("orphan", [chapter("source-chapter", "1")])
    service = FakeService(database, [])
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library"),
        database,
        service,
        RecordingWorker(),
    )
    await monitor.queue_missing("orphan")
    entry = service.list_wanted()[0]
    job = database.list_jobs()[0]
    database.update_job(job["id"], status="downloading" if still_active else "failed")

    await monitor.recover_wanted_slots(entry)

    attempts = {
        item["channel"]: item
        for item in database.wanted_attempts("orphan")["chapter:1"]
    }
    assert attempts["sources"]["outcome"] == (
        "pending" if still_active else "unavailable"
    )
    if still_active:
        assert attempts["sources"]["detail"] == "already downloading"
        assert "indexer_chapter" not in attempts
    else:
        assert attempts["indexer_chapter"]["outcome"] == "unavailable"


@pytest.mark.asyncio
async def test_source_recovery_recognizes_a_job_for_an_expected_slot(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database)
    service = FakeService(database, [])
    monitor = ReleaseMonitor(
        Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library"),
        database,
        service,
        RecordingWorker(),
    )
    entry = {
        "manga": database.get_manga("orphan"),
        "chapters": [{"id": "expected-1", "chapter": "1", "provider": "expected"}],
    }
    database.upsert_chapters("orphan", [chapter("source-chapter", "1")])
    await monitor.queue_missing("orphan")

    await monitor.recover_wanted_slots(entry)

    attempts = database.wanted_attempts("orphan")["chapter:1"]
    assert len(attempts) == 1
    assert attempts[0]["channel"] == "sources"
    assert attempts[0]["outcome"] == "queued"


def _budget_settings(tmp_path: Path, **overrides: object) -> Settings:
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        wanted_search_enabled=False,
    )
    return settings.model_copy(update=overrides)


@pytest.mark.asyncio
async def test_cycle_budget_checks_hot_series_first_and_a_restart_resumes(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "hot",
            "title": "Hot",
            "status": "ongoing",
            "provider": "mangadex",
        },
        "en",
        "all",
    )
    database.upsert_chapters(
        "hot",
        [{**chapter("hot-1", "10"), "publish_at": datetime.now(UTC).isoformat()}],
    )
    database.upsert_manga(
        {
            "id": "cold",
            "title": "Cold",
            "status": "completed",
            "provider": "mangadex",
        },
        "en",
        "all",
    )
    database.upsert_chapters(
        "cold",
        [{**chapter("cold-1", "1"), "publish_at": "2000-01-01T00:00:00+00:00"}],
    )
    settings = _budget_settings(tmp_path, monitor_cycle_budget_seconds=0)
    service = FakeService(database, [[], []])
    refreshed: list[str] = []
    refresh_manga = service.refresh_manga

    async def tracking(manga_id: str, language: str) -> dict:
        refreshed.append(manga_id)
        return await refresh_manga(manga_id, language)

    service.refresh_manga = tracking  # type: ignore[method-assign]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )

    first = await monitor.run_cycle()

    assert first["checked"] == 1
    assert first["deferred"] == 1
    assert refreshed == ["hot"]
    assert database.get_manga("cold")["last_checked_at"] is None
    assert database.get_manga("hot")["last_check_error"] is None

    restarted = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    second = await restarted.run_cycle()

    assert second["checked"] == 1
    assert second["deferred"] == 0
    assert refreshed == ["hot", "cold"]
    assert database.get_manga("cold")["last_checked_at"] is not None


@pytest.mark.asyncio
async def test_a_timed_out_series_backs_off_for_six_hours(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {"id": "slow", "title": "Slow", "status": "ongoing", "provider": "mangadex"},
        "en",
        "all",
    )
    database.upsert_chapters(
        "slow",
        [{**chapter("slow-1", "3"), "publish_at": datetime.now(UTC).isoformat()}],
    )
    settings = _budget_settings(tmp_path, monitor_series_timeout_seconds=0.05)
    service = FakeService(database, [])
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    calls = 0

    async def slow(manga_id: str) -> dict:
        nonlocal calls
        calls += 1
        await asyncio.sleep(2)
        return {"queued": 0}

    monitor.refresh_one = slow  # type: ignore[method-assign]
    result = await monitor.run_cycle()
    assert result["checked"] == 1
    assert "TimeoutError" in database.get_manga("slow")["last_check_error"]

    with database.connect() as connection:
        connection.execute(
            "UPDATE manga SET last_checked_at=? WHERE id=?",
            ((datetime.now(UTC) - timedelta(hours=2)).isoformat(), "slow"),
        )
    await monitor.run_cycle()
    assert calls == 1


@pytest.mark.asyncio
async def test_existing_mode_records_the_check_so_the_next_cycle_skips_it(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {"id": "shelf", "title": "Shelf", "provider": "mangadex"},
        "en",
        "existing",
    )
    settings = _budget_settings(tmp_path)
    service = FakeService(database, [])
    service.refresh_metadata = AsyncMock()  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )

    assert (await monitor.run_cycle())["checked"] == 1
    service.refresh_metadata.assert_awaited_once_with("shelf")
    assert database.get_manga("shelf")["last_checked_at"] is not None
    assert not database.get_manga("shelf")["monitor_initialized"]

    assert (await monitor.run_cycle())["checked"] == 0
    service.refresh_metadata.assert_awaited_once()


@pytest.mark.asyncio
async def test_suwayomi_is_held_only_for_series_that_read_through_it(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {"id": "plain", "title": "Plain", "provider": "mangadex", "status": "ongoing"},
        "en",
        "all",
    )
    settings = _budget_settings(
        tmp_path,
        suwayomi_enabled=True,
        suwayomi_mode="managed",
    )
    service = FakeService(database, [[], []])
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    entered = 0
    order: list[str] = []

    @asynccontextmanager
    async def session():
        nonlocal entered
        entered += 1
        order.append("open")
        yield
        order.append("close")

    async def hook() -> None:
        order.append("hook")
        assert monitor.suwayomi_batch_active is False

    monitor.suwayomi_session = session
    monitor.after_suwayomi_batch = hook

    await monitor.run_cycle()
    assert entered == 0
    assert order == []

    database.upsert_manga(
        {
            "id": "mapped",
            "title": "Mapped",
            "provider": "catalogue",
            "status": "ongoing",
        },
        "en",
        "all",
    )
    database.upsert_release_source(
        "mapped",
        provider="suwayomi",
        provider_manga_id="suwayomi-42",
        title="Mapped",
        source_url="https://example.test/mapped",
        source_name="Example",
        language="en",
        match_confidence=1,
        match_reason="test",
    )
    await monitor.run_cycle()
    assert entered == 1
    assert order == ["open", "close", "hook"]
    assert database.get_manga("mapped")["last_checked_at"] is not None


@pytest.mark.asyncio
async def test_minimum_off_defers_suwayomi_series_without_a_failure(tmp_path):
    from tankarr.suwayomi_runtime import SuwayomiDeferred

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "mapped",
            "title": "Mapped",
            "provider": "catalogue",
            "status": "ongoing",
        },
        "en",
        "all",
    )
    database.upsert_release_source(
        "mapped",
        provider="suwayomi",
        provider_manga_id="suwayomi-42",
        title="Mapped",
        source_url="https://example.test/mapped",
        source_name="Example",
        language="en",
        match_confidence=1,
        match_reason="test",
    )
    settings = _budget_settings(
        tmp_path,
        suwayomi_enabled=True,
        suwayomi_mode="managed",
    )
    service = FakeService(database, [[]])
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )

    @asynccontextmanager
    async def session():
        raise SuwayomiDeferred("within minimum off")
        yield  # pragma: no cover - the hold is refused before the body

    covers = 0

    async def drain() -> None:
        nonlocal covers
        covers += 1

    monitor.suwayomi_session = session
    monitor.during_suwayomi_hold = drain
    result = await monitor.run_cycle()
    assert result["deferred"] == 1
    assert result["checked"] == 0
    assert result["errors"] == []
    assert covers == 0
    assert database.get_manga("mapped")["last_checked_at"] is None


def _map_source(
    database: Database,
    manga_id: str,
    *,
    provider: str = "suwayomi",
    provider_manga_id: str = "source-1",
    source_name: str = "Manga Ball",
    language: str = "en",
    error: str | None = None,
    checked_at: str | None = None,
    enabled: bool = True,
) -> None:
    database.upsert_release_source(
        manga_id,
        provider=provider,
        provider_manga_id=provider_manga_id,
        title="Example",
        source_url=f"https://example.test/{provider_manga_id}",
        source_name=source_name,
        language=language,
        match_confidence=1,
        match_reason="test",
    )
    if error:
        database.record_release_source_result(
            manga_id, provider, provider_manga_id, error=error
        )
    if checked_at is not None or not enabled:
        with database.connect() as connection:
            connection.execute(
                """
                UPDATE manga_release_source
                SET last_checked_at=COALESCE(?, last_checked_at), enabled=?
                WHERE manga_id=? AND provider=? AND provider_manga_id=?
                """,
                (checked_at, int(enabled), manga_id, provider, provider_manga_id),
            )


class _RecordingSources:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool, bool]] = []

    async def refresh_mappings(
        self,
        manga_id: str,
        *,
        monitor_new: bool,
        errors_only: bool = False,
        stored_new: list[str] | None = None,
    ) -> dict:
        self.calls.append((manga_id, monitor_new, errors_only))
        return {"seen": 0, "new_chapter_ids": [], "sources": []}


@pytest.mark.asyncio
async def test_all_mode_rechecks_a_stale_mapping_error_before_the_series_interval(
    tmp_path,
):
    from tankarr.release_sources import ReleaseSourceManager
    from tests.test_release_sources import FakeProvider

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "stale",
            "title": "Stale",
            "status": "completed",
            "provider": "catalogue",
        },
        "en",
        "all",
    )
    database.record_monitor_result("stale")
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    _map_source(
        database,
        "stale",
        error="Cloudflare bypass currently disabled",
        checked_at=old,
    )
    provider = FakeProvider([], {"source-1": []})
    service = FakeService(database, [[]])
    monitor = ReleaseMonitor(
        _budget_settings(tmp_path),
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
        ReleaseSourceManager(database, {"suwayomi": provider}),
    )

    assert (await monitor.run_cycle())["checked"] == 1
    assert provider.chapters == {"source-1": []}
    mapping = database.list_release_sources("stale")[0]
    assert mapping["last_error"] is None
    assert (await monitor.run_cycle())["checked"] == 0


@pytest.mark.asyncio
async def test_a_disabled_or_fresh_mapping_error_does_not_pull_a_checked_series(
    tmp_path,
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "quiet",
            "title": "Quiet",
            "status": "completed",
            "provider": "catalogue",
        },
        "en",
        "all",
    )
    database.record_monitor_result("quiet")
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    _map_source(
        database,
        "quiet",
        error="Cloudflare bypass currently disabled",
        checked_at=old,
        enabled=False,
    )
    service = FakeService(database, [])
    monitor = ReleaseMonitor(
        _budget_settings(tmp_path),
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    monitor.refresh_one = AsyncMock(return_value={"queued": 0})  # type: ignore[method-assign]

    assert (await monitor.run_cycle())["checked"] == 0
    monitor.refresh_one.assert_not_awaited()

    _map_source(
        database,
        "quiet",
        provider_manga_id="fresh",
        error="HTTP 403",
        checked_at=datetime.now(UTC).isoformat(),
    )
    assert (await monitor.run_cycle())["checked"] == 0
    monitor.refresh_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_mode_retries_only_the_failed_mapping_and_holds_suwayomi(
    tmp_path,
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "shelf",
            "title": "Shelf",
            "status": "completed",
            "provider": "catalogue",
        },
        "en",
        "existing",
    )
    _map_source(
        database,
        "shelf",
        error="Cloudflare bypass currently disabled",
        checked_at=(datetime.now(UTC) - timedelta(days=40)).isoformat(),
    )
    settings = _budget_settings(
        tmp_path, suwayomi_enabled=True, suwayomi_mode="managed"
    )
    service = FakeService(database, [])
    service.refresh_metadata = AsyncMock()  # type: ignore[attr-defined]
    sources = _RecordingSources()
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
        sources,  # type: ignore[arg-type]
    )
    entered = 0

    @asynccontextmanager
    async def session():
        nonlocal entered
        entered += 1
        yield

    monitor.suwayomi_session = session
    monitor.refresh_one = AsyncMock(return_value={"queued": 0})  # type: ignore[method-assign]

    assert (await monitor.run_cycle())["checked"] == 1
    assert entered == 1
    assert sources.calls == [("shelf", False, True)]
    monitor.refresh_one.assert_not_awaited()
    service.refresh_metadata.assert_awaited_once_with("shelf")


@pytest.mark.asyncio
async def test_existing_mode_does_not_start_suwayomi_for_a_healthy_mapping(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "shelf",
            "title": "Shelf",
            "status": "completed",
            "provider": "catalogue",
        },
        "en",
        "existing",
    )
    _map_source(database, "shelf")
    settings = _budget_settings(
        tmp_path, suwayomi_enabled=True, suwayomi_mode="managed"
    )
    service = FakeService(database, [])
    service.refresh_metadata = AsyncMock()  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    entered = 0

    @asynccontextmanager
    async def session():
        nonlocal entered
        entered += 1
        yield

    monitor.suwayomi_session = session

    assert (await monitor.run_cycle())["checked"] == 1
    assert entered == 0
    service.refresh_metadata.assert_awaited_once_with("shelf")


@pytest.mark.asyncio
async def test_a_non_suwayomi_error_does_not_start_suwayomi(tmp_path):
    from tankarr.release_sources import ReleaseSourceManager
    from tests.test_release_sources import FakeProvider

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {
            "id": "shelf",
            "title": "Shelf",
            "status": "completed",
            "provider": "catalogue",
        },
        "en",
        "existing",
    )
    _map_source(database, "shelf", provider_manga_id="healthy")
    _map_source(
        database,
        "shelf",
        provider="alternate",
        provider_manga_id="broken",
        source_name="Alternate",
        error="HTTP 403",
        checked_at=(datetime.now(UTC) - timedelta(days=40)).isoformat(),
    )
    suwayomi = FakeProvider([], {"healthy": []})
    alternate = FakeProvider([], {"broken": []})
    asked: list[str] = []

    async def ask(provider: str, manga_id: str, language: str) -> list:
        asked.append(provider)
        return []

    suwayomi.list_chapters = lambda manga_id, language: ask(  # type: ignore[method-assign]
        "suwayomi", manga_id, language
    )
    alternate.list_chapters = lambda manga_id, language: ask(  # type: ignore[method-assign]
        "alternate", manga_id, language
    )
    settings = _budget_settings(
        tmp_path, suwayomi_enabled=True, suwayomi_mode="managed"
    )
    service = FakeService(database, [])
    service.refresh_metadata = AsyncMock()  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
        ReleaseSourceManager(database, {"suwayomi": suwayomi, "alternate": alternate}),
    )
    entered = 0

    @asynccontextmanager
    async def session():
        nonlocal entered
        entered += 1
        yield

    monitor.suwayomi_session = session

    assert (await monitor.run_cycle())["checked"] == 1
    assert entered == 0
    assert asked == ["alternate"]
    broken = database.get_release_source("shelf", "alternate", "broken")
    assert broken["last_error"] is None


@pytest.mark.asyncio
async def test_mapping_error_rechecks_stay_inside_the_cycle_budget(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    for manga_id in ("alpha", "beta"):
        database.upsert_manga(
            {
                "id": manga_id,
                "title": manga_id,
                "status": "completed",
                "provider": "catalogue",
            },
            "en",
            "existing",
        )
        _map_source(
            database,
            manga_id,
            provider="alternate",
            provider_manga_id=manga_id,
            source_name="Alternate",
            error="HTTP 503",
            checked_at=old,
        )
    service = FakeService(database, [])
    service.refresh_metadata = AsyncMock()  # type: ignore[attr-defined]
    sources = _RecordingSources()
    monitor = ReleaseMonitor(
        _budget_settings(tmp_path, monitor_cycle_budget_seconds=0),
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
        sources,  # type: ignore[arg-type]
    )

    result = await monitor.run_cycle()

    assert result["checked"] == 1
    assert result["deferred"] == 1
    assert sources.calls == [("alpha", False, True)]
