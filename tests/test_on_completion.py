"""Series followed without downloading until the work is completed."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.monitor import ReleaseMonitor
from tankarr.monitoring import publication_completed
from tankarr.service import TankarrService

MANGA_ID = "manga-1"


def work(status: str = "ongoing") -> dict:
    return {
        "id": MANGA_ID,
        "provider": "catalogue",
        "title": "Example",
        "description": "",
        "cover_url": None,
        "authors": [],
        "original_language": "ja",
        "status": status,
    }


def chapter(number: str) -> dict:
    return {
        "id": f"release-{number}",
        "manga_id": MANGA_ID,
        "volume": None,
        "chapter": number,
        "title": "",
        "language": "en",
        "provider": "mangadex",
        "groups": [],
        "publish_at": None,
        "source_url": f"https://example.test/{number}",
        "pages": 20,
        "version": 1,
    }


def make_monitor(
    tmp_path: Path, **overrides: object
) -> tuple[Database, ReleaseMonitor, SimpleNamespace]:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        **overrides,
    )
    settings.data_dir.mkdir(parents=True)
    settings.library_dir.mkdir(parents=True)
    database = Database(settings.data_dir / "tankarr.sqlite3")
    database.initialize()
    service = TankarrService(
        settings, database, SimpleNamespace(name="mangadex"), SimpleNamespace()
    )
    notifier = SimpleNamespace(
        configured=True, series_completed=AsyncMock(), send=AsyncMock()
    )
    service.notifier = notifier
    worker = SimpleNamespace(enqueue=AsyncMock())
    return database, ReleaseMonitor(settings, database, service, worker), notifier


def catalogue_status(database: Database, status: str, source: str = "mangabaka"):
    with database.connect() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO metadata_source_record (manga_id, entity_type, "
            "entity_key, source, external_id, match_confidence, match_reason, "
            "data_json, raw_json, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                MANGA_ID,
                "work",
                "",
                source,
                "1",
                1.0,
                "test",
                f'{{"status": "{status}"}}',
                "{}",
                "2026-12-01T00:00:00+00:00",
            ),
        )


def wanted_titles(monitor: ReleaseMonitor) -> list[str]:
    return [entry["manga"]["title"] for entry in monitor.service.list_wanted()]


@pytest.mark.parametrize(
    ("status", "override", "expected"),
    [
        ("completed", None, True),
        ("ended", None, True),
        ("ongoing", None, False),
        ("hiatus", None, False),
        ("cancelled", None, False),
        ("abandoned", None, False),
        (None, None, False),
        ("ongoing", "ended", True),
        ("completed", "continuing", False),
        ("completed", "hiatus", False),
    ],
)
def test_only_a_real_ending_counts_as_completed(status, override, expected):
    manga = {"status": status, "status_override": override}
    assert publication_completed(manga) is expected


def test_the_reference_catalogue_wins_over_the_other_records():
    manga = {
        "status": "completed",
        "publication_signals": {"mangabaka": "ongoing", "myanimelist": "completed"},
    }
    assert publication_completed(manga, {"status": "completed"}) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ongoing", "hiatus", "cancelled"])
async def test_a_waiting_series_stays_out_of_wanted(tmp_path: Path, status: str):
    database, monitor, notifier = make_monitor(tmp_path)
    database.upsert_manga(work(status), "en", "all")
    database.upsert_chapters(MANGA_ID, [chapter("1"), chapter("2")], monitor_new=True)
    catalogue_status(database, status)
    assert wanted_titles(monitor) == ["Example"]

    configured = await monitor.configure_monitor_mode(MANGA_ID, "on_completion")

    assert configured["monitored"] is True
    assert not configured["auto_download"]
    assert configured["queued"] == 0
    # A source read while it waits must not bring anything back either.
    database.upsert_chapters(MANGA_ID, [chapter("3")], monitor_new=False)
    assert await monitor.start_completed_series() == {"started": [], "queued": 0}
    assert wanted_titles(monitor) == []
    assert await monitor.queue_missing(MANGA_ID) == 0
    assert database.get_manga(MANGA_ID)["monitor_mode"] == "on_completion"
    notifier.series_completed.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_completed_work_becomes_wanted_and_is_announced_once(tmp_path: Path):
    database, monitor, notifier = make_monitor(tmp_path)
    database.upsert_manga(work(), "en", "on_completion")
    database.upsert_chapters(MANGA_ID, [chapter("1"), chapter("2")], monitor_new=False)
    database.record_monitor_result(MANGA_ID)
    catalogue_status(database, "ongoing")
    assert (await monitor.start_completed_series())["started"] == []

    catalogue_status(database, "completed")
    outcome = await monitor.start_completed_series()

    # The Wanted pass chooses books or chapters before anything is queued.
    assert outcome == {"started": ["Example"], "queued": 0}
    assert database.wanted_search_states() == {}
    series = database.get_manga(MANGA_ID)
    assert series["monitor_mode"] == "all"
    assert series["monitored"] and series["auto_download"]
    assert wanted_titles(monitor) == ["Example"]
    # Its sources were not read while it waited: they are due right now, not
    # at the weekly interval of a finished work.
    assert [item["id"] for item in monitor._due_series()] == [MANGA_ID]
    notifier.series_completed.assert_awaited_once()

    assert (await monitor.start_completed_series())["started"] == []
    notifier.series_completed.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_queue_does_not_lose_the_series(tmp_path: Path, monkeypatch):
    database, monitor, notifier = make_monitor(tmp_path, wanted_search_enabled=False)
    database.upsert_manga(work("completed"), "en", "on_completion")
    monkeypatch.setattr(
        monitor, "queue_missing", AsyncMock(side_effect=RuntimeError("busy"))
    )

    assert (await monitor.start_completed_series())["started"] == ["Example"]
    assert database.get_manga(MANGA_ID)["monitor_mode"] == "all"
    notifier.series_completed.assert_awaited_once()


@pytest.mark.asyncio
async def test_without_a_wanted_search_the_known_releases_are_queued(tmp_path: Path):
    database, monitor, _notifier = make_monitor(tmp_path, wanted_search_enabled=False)
    database.upsert_manga(work("completed"), "en", "on_completion")
    database.upsert_chapters(MANGA_ID, [chapter("1"), chapter("2")], monitor_new=False)

    assert await monitor.start_completed_series() == {
        "started": ["Example"],
        "queued": 2,
    }


@pytest.mark.asyncio
async def test_the_monitor_cycle_starts_completed_series(tmp_path: Path, monkeypatch):
    database, monitor, _notifier = make_monitor(tmp_path)
    database.upsert_manga(work("completed"), "en", "on_completion")
    refreshed = AsyncMock(return_value={"queued": 0})
    monkeypatch.setattr(monitor, "refresh_one", refreshed)

    await monitor.run_cycle(include_wanted=False)

    assert database.get_manga(MANGA_ID)["monitor_mode"] == "all"
    refreshed.assert_awaited_once_with(MANGA_ID)


def test_the_profile_is_chosen_through_the_api(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        metadata_enabled=False,
        suwayomi_enabled=False,
        update_check_enabled=False,
    )
    with TestClient(create_app(settings)) as client:
        client.app.state.database.upsert_manga(work(), "en", "all")
        client.app.state.database.upsert_chapters(
            MANGA_ID, [chapter("1")], monitor_new=True
        )
        answer = client.patch(
            f"/api/manga/{MANGA_ID}", json={"monitor_mode": "on_completion"}
        )
        assert answer.status_code == 200, answer.text
        assert answer.json()["monitor_mode"] == "on_completion"
        assert client.get("/api/wanted?fresh=true").json() == []
        assert (
            client.patch(
                f"/api/manga/{MANGA_ID}", json={"monitor_mode": "someday"}
            ).status_code
            == 422
        )
