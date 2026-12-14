from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tankarr.chapter_map import entries_from_releases
from tankarr.config import Settings
from tankarr.monitor import ReleaseMonitor
from tests.test_deletion import (
    add_downloaded_chapter,
    chapter,
    make_service,
    manga,
)


def _series_with_book_one_as_chapters(tmp_path: Path):
    database, service, _komga = make_service(tmp_path)
    manga_data = manga()
    database.upsert_manga(manga_data, "en", "all")
    for number in ("1", "2"):
        row = {**chapter(f"c{number}", number), "volume": None}
        add_downloaded_chapter(database, tmp_path / "library", manga_data, row)
    database.replace_chapter_map(
        "manga-1",
        "operator",
        entries_from_releases(
            [{"volume": "1", "chapter": "1-2"}, {"volume": "2", "chapter": "3-4"}]
        ),
    )
    return database, service


def test_a_book_held_only_as_chapters_is_found(tmp_path: Path):
    _database, service = _series_with_book_one_as_chapters(tmp_path)

    # Book 2 has no chapters on disk: it is simply missing, not a placeholder.
    assert service.chapter_covered_books("manga-1") == [1]


def _monitor(tmp_path, database, service, *, enabled=True):
    hunted: list[tuple[str, list[int]]] = []

    async def hunt_books(manga, data, missing):
        hunted.append((str(manga["id"]), list(missing)))
        return {"grabbed": [{"volume": missing[0]}], "errors": []}

    monitor = SimpleNamespace(
        settings=Settings(
            data_dir=tmp_path / "data",
            library_dir=tmp_path / "library",
            book_upgrade_enabled=enabled,
        ),
        database=database,
        service=service,
        torrents=SimpleNamespace(
            prowlarr=SimpleNamespace(enabled=True, configured=True),
            direct_available=False,
        ),
        _book_upgrade_attempts={},
        _hunt_books=hunt_books,
    )
    return monitor, hunted


@pytest.mark.asyncio
async def test_book_upgrade_is_opt_in(tmp_path: Path):
    database, service = _series_with_book_one_as_chapters(tmp_path)
    monitor, hunted = _monitor(tmp_path, database, service, enabled=False)

    assert await ReleaseMonitor.upgrade_chapters_to_books(monitor) == 0
    assert hunted == []


@pytest.mark.asyncio
async def test_book_upgrade_hunts_the_book_once_per_cooldown(tmp_path: Path):
    database, service = _series_with_book_one_as_chapters(tmp_path)
    monitor, hunted = _monitor(tmp_path, database, service)

    assert await ReleaseMonitor.upgrade_chapters_to_books(monitor) == 1
    assert await ReleaseMonitor.upgrade_chapters_to_books(monitor) == 0
    assert hunted == [("manga-1", [1])]
    # The chapters stay: replacing them is the duplicate cleanup's call.
    assert all(
        row["downloaded"]
        for row in database.list_chapters("manga-1", "en")
        if row["id"] in {"c1", "c2"}
    )


@pytest.mark.asyncio
async def test_book_upgrade_skips_a_book_already_downloading(tmp_path: Path):
    database, service = _series_with_book_one_as_chapters(tmp_path)
    monitor, hunted = _monitor(tmp_path, database, service)
    monitor.database = SimpleNamespace(
        list_monitored_manga=database.list_monitored_manga,
        get_series_metadata=database.get_series_metadata,
        pending_book_volumes=lambda ids: {"manga-1": {"1"}},
    )

    assert await ReleaseMonitor.upgrade_chapters_to_books(monitor) == 0
    assert hunted == []
