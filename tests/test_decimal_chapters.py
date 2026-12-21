"""Decimal chapters: the official ones count everywhere, split parts nowhere."""

from __future__ import annotations

from pathlib import Path

import pytest

from tankarr.chapter_map import MapEntry
from tankarr.chapter_mapping import build_chapter_index, series_decimal_labels
from tankarr.database import Database
from tankarr.series_unit import select_releases
from tests.test_deletion import chapter, manga

OFFICIAL = ["7.2", "7.3", "8.1", "9.1"]
VIZ_MAP = [
    MapEntry(("1",), ("0.1", "0.2", "1.1", "1.2"), True, "viz"),
    MapEntry(("2",), ("1.3", "2.1", "3.1"), True, "viz"),
]


def _series(tmp_path: Path, metadata: dict, entries, numbers) -> Database:
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(manga(), "en", "all")
    for source in {entry.source for entry in entries}:
        database.replace_chapter_map("manga-1", source, entries)
    database.save_series_metadata(
        "manga-1",
        metadata,
        artwork_path=None,
        artwork_sha256=None,
        artwork_media_type=None,
        source_status=[],
    )
    database.upsert_chapters(
        "manga-1",
        [{**chapter(f"c{number}", number), "volume": None} for number in numbers],
    )
    return database


def _wanted_and_grabbed(database: Database) -> tuple[set[str], set[str]]:
    row = database.get_manga("manga-1")
    metadata = database.get_series_metadata("manga-1")["data"]
    index = build_chapter_index(
        row,
        metadata,
        database.list_chapters("manga-1", "en"),
        chapter_map=database.chapter_map("manga-1"),
    )
    wanted = {str(slot["chapter"]) for slot in index["slots"] if slot.get("releases")}
    grabbed = {
        str(release["chapter"])
        for release in database._preferred_missing_releases(
            "manga-1", None, include_active=False
        )
    }
    return wanted, grabbed


def test_official_decimal_chapters_are_shown_and_can_be_queued(tmp_path: Path):
    database = _series(
        tmp_path,
        {
            "title": "Example",
            "status": "hiatus",
            "official_uncollected_chapters": OFFICIAL,
        },
        VIZ_MAP,
        OFFICIAL,
    )
    wanted, grabbed = _wanted_and_grabbed(database)
    assert wanted == set(OFFICIAL)
    assert grabbed == set(OFFICIAL)


@pytest.mark.parametrize("source", ["mangadex_aggregate", "wikipedia"])
def test_split_parts_in_an_automatic_map_are_not_chapters(tmp_path: Path, source: str):
    entries = [
        MapEntry(("1",), ("1", "2", "3", "3.5"), True, source),
        MapEntry(("2",), ("4", "5", "6"), True, source),
    ]
    database = _series(
        tmp_path,
        {"title": "Example", "status": "ongoing"},
        entries,
        ["1", "2", "3", "3.5", "4"],
    )
    wanted, grabbed = _wanted_and_grabbed(database)
    assert wanted == grabbed == {"1", "2", "3", "4"}


def test_a_decimal_that_completes_the_catalogued_total_is_a_chapter():
    releases = [
        {"id": number, "chapter": number, "provider": "mangadex"}
        for number in ("1", "2", "3")
    ]
    entries = [MapEntry(("1",), ("1", "2", "2.5", "3"), True, "mangadex_aggregate")]
    labels = series_decimal_labels(
        {"status": "completed"},
        {"status": "completed", "chapter_count": 4},
        releases,
        entries,
    )
    assert labels == {"2.5"}


def test_one_book_does_not_switch_a_decimal_series_to_volumes():
    releases = [
        {**chapter(f"c{number}", number), "volume": None} for number in OFFICIAL
    ]
    releases.append(
        {
            **chapter("vol-1", "1"),
            "chapter": None,
            "volume": "1",
            "release_unit": "volume",
            "title": "Volume 1",
        }
    )
    unit, selected = select_releases(
        {**manga(), "monitor_mode": "all"},
        {"status": "ongoing"},
        releases,
        canonical_labels=frozenset(OFFICIAL),
    )
    assert unit["unit"] == "chapters"
    assert {item["chapter"] for item in selected} == set(OFFICIAL)
