"""A wanted chapter asks for a book only when a published book may hold it."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import tankarr.volume_hunt as volume_hunt
from tankarr.chapter_map import MapEntry
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.monitor import ReleaseMonitor
from tankarr.wanted_recovery import in_no_book_yet
from tests.test_monitor import FakeService, FakeTorrents, RecordingWorker, seed_orphan


def spans(*books: tuple[int, int, int]) -> list[MapEntry]:
    return [
        MapEntry(
            (str(book),),
            tuple(str(n) for n in range(first, last + 1)),
            True,
            "operator",
        )
        for book, first, last in books
    ]


# The publisher's edition is at book 22. The map follows the original edition,
# which is ahead: it already places chapters 193-255 in books 23-29.
AHEAD = spans(
    *((book, (book - 1) * 9 + 1, book * 9) for book in range(1, 22)),
    (22, 190, 192),
    (23, 193, 246),
    (29, 247, 255),
)
PUBLISHER = {
    "status": "ongoing",
    "volume_count": 26,
    "official_tracker": {"source": "viz", "language": "en", "volume_count": 22},
    "official_uncollected_chapters": [str(n) for n in range(193, 257)],
}


@pytest.fixture
def hunt(tmp_path: Path, monkeypatch):
    """Run both ways a wanted chapter can ask for books; return what was asked."""

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database, "m")
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = FakeService(database, [])
    service.settings = settings  # type: ignore[attr-defined]
    monitor = ReleaseMonitor(settings, database, service, RecordingWorker())  # type: ignore[arg-type]
    monitor.torrents = FakeTorrents()  # type: ignore[assignment]
    monitor.torrents.search = AsyncMock(return_value={"results": [], "errors": []})
    monitor.torrents.grab = AsyncMock()
    asked: set[int] = set()

    async def fake_hunt(_torrents, *, missing_volumes, **_kwargs):
        asked.update(missing_volumes)
        return {
            "grabbed": [],
            "errors": [],
            "searched_volumes": list(missing_volumes),
        }

    monkeypatch.setattr(volume_hunt, "hunt_volumes", fake_hunt)

    async def run(metadata, entries, *chapters, volume=None):
        monkeypatch.setattr(
            database, "get_series_metadata", lambda _manga_id: {"data": metadata}
        )
        if entries:
            database.replace_chapter_map("m", "operator", entries)
        rows = [
            {"id": f"x{n}", "chapter": str(n), "volume": None, "expected": True}
            for n in chapters
        ]
        if volume is not None:
            rows.append({"id": "v", "chapter": None, "volume": str(volume)})
        manga = database.get_manga("m")
        await monitor._hunt_missing_volumes(
            {"manga": manga, "chapters": rows}, chapter_fallback=True
        )
        for row in rows:
            if row["chapter"]:
                await monitor._recover_one_chapter(manga, row)
        return asked

    run.monitor = monitor
    run.database = database
    return run


@pytest.mark.asyncio
async def test_uncollected_chapters_ask_for_no_book_but_are_still_searched(hunt):
    # Chapters 1-250 are on disk one by one; books 2-21 are not.
    assert await hunt(PUBLISHER, AHEAD, *range(251, 257)) == set()

    hunt.monitor.torrents.grab.assert_not_awaited()
    queries = [call.args[1] for call in hunt.monitor.torrents.search.await_args_list]
    for number in range(251, 257):
        assert any(str(number) in query for query in queries)
        attempts = {
            item["channel"]: item
            for item in hunt.database.wanted_attempts("m")[f"chapter:{number}"]
        }
        assert attempts["indexer_chapter"]["outcome"] == "not_offered"
        assert "no published book" in attempts["indexer_book"]["detail"]


@pytest.mark.asyncio
async def test_a_chapter_inside_a_missing_book_asks_for_that_book_only(hunt):
    assert await hunt(PUBLISHER, AHEAD, 100, 256) == {12}


@pytest.mark.asyncio
async def test_a_wanted_book_is_searched_beside_uncollected_chapters(hunt):
    assert await hunt(PUBLISHER, AHEAD, 256, volume=5) == {5}


@pytest.mark.asyncio
async def test_without_any_mapping_every_missing_book_is_still_asked_for(hunt):
    metadata = {"status": "ongoing", "volume_count": 3}
    assert await hunt(metadata, [], 7) == {1, 2, 3}


@pytest.mark.parametrize(
    ("metadata", "entries", "chapter", "expected"),
    [
        # No publisher list: the map reaches the newest book, or it does not.
        ({"volume_count": 2}, spans((1, 1, 5), (2, 6, 10)), "11", True),
        ({"volume_count": 3}, spans((1, 1, 5), (2, 6, 10)), "11", False),
        ({}, spans((1, 1, 5), (2, 6, 10)), "11", False),
        # Missing inside the map is unknown, not uncollected.
        ({"volume_count": 2}, spans((1, 1, 5), (2, 7, 10)), "6", False),
        # A finished one-book work, listed by chapter only.
        (
            {
                "status": "ended",
                "volume_count": 1,
                "official_tracker": {"language": "en", "volume_count": None},
                "official_uncollected_chapters": ["1"],
            },
            [],
            "1",
            False,
        ),
        # A new series the publisher has collected nothing of.
        (
            {
                "status": "ongoing",
                "volume_count": 2,
                "official_tracker": {"language": "en", "volume_count": None},
                "official_uncollected_chapters": ["1"],
            },
            [],
            "1",
            True,
        ),
        # The list of another language's edition says nothing here.
        (
            {
                "status": "ongoing",
                "official_tracker": {"language": "fr", "volume_count": 2},
                "official_uncollected_chapters": ["11"],
            },
            [],
            "11",
            False,
        ),
    ],
)
def test_only_evidence_rules_a_book_out(metadata, entries, chapter, expected):
    manga = {"id": "m", "preferred_language": "en"}
    assert in_no_book_yet(manga, metadata, chapter, entries) is expected
