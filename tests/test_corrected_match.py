"""Correcting a wrong catalogue match leaves nothing of the old work behind."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tankarr.chapter_map import MapEntry
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.metadata.book_boundaries import (
    ERROR,
    NONE,
    BookBoundaryFetcher,
    BoundaryReport,
)
from tankarr.metadata.service import MetadataService, names_another_work
from tankarr.release_slots import list_slots
from tests.test_metadata import CompleteFakeMetadataSource, fake_record, seed
from tests.test_published_works import work

OLD, NEW = "1", "2"
TRACKER = {
    "source": "viz",
    "volume_count": 9,
    "latest_chapter": "90",
    "uncollected_chapters": ["89", "90"],
}
OLD_MAP = [MapEntry(("1",), ("1", "2"), True), MapEntry(("2",), ("3", "4"), True)]


class Catalogue(CompleteFakeMetadataSource):
    name = "mangabaka"
    label = "MangaBaka"

    def __init__(self, status: str):
        super().__init__(
            [
                fake_record(OLD, source="mangabaka", status=status),
                fake_record(NEW, source="mangabaka", status=status),
            ]
        )
        self.works = {OLD: [work("7", "2020-01-01")], NEW: []}

    async def list_works(self, external_id: str) -> list[dict[str, Any]]:
        if isinstance(self.works[external_id], Exception):
            raise self.works[external_id]
        return self.works[external_id]


class Boundaries(BookBoundaryFetcher):
    """VIZ publishes the old work only, unless told otherwise."""

    report: BoundaryReport

    async def fetch_report(self, canonical: dict[str, Any]) -> BoundaryReport:
        return self.report


def build(tmp_path: Path, *, status: str = "ongoing"):
    settings = Settings(data_dir=tmp_path, library_dir=tmp_path / "library")
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    seed(database)
    catalogue = Catalogue(status)
    fetcher = Boundaries(settings)
    fetcher.report = BoundaryReport(
        source="wikipedia",
        entries=OLD_MAP,
        tracker=TRACKER,
        outcomes={"viz": NONE, "wikipedia": NONE},
    )
    service = MetadataService(
        settings, database, None, {}, [catalogue], boundary_fetcher=fetcher
    )
    return database, service, catalogue, fetcher


def stored(database: Database) -> dict[str, Any]:
    return database.get_series_metadata("manga-1")["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ongoing", "ended"])
@pytest.mark.parametrize("outcome", [NONE, ERROR])
@pytest.mark.parametrize("cleared_first", [False, True])
async def test_a_corrected_match_drops_the_old_works_books_and_chapters(
    tmp_path: Path, status: str, outcome: str, cleared_first: bool
):
    database, service, catalogue, fetcher = build(tmp_path, status=status)
    own = [MapEntry(("9",), ("90",), True, "operator")]
    try:
        await service.update_manual_correlations("manga-1", {"mangabaka": OLD})
        assert stored(database)["official_uncollected_chapters"] == ["89", "90"]
        assert stored(database)["english_volume_count"] == 9
        assert list_slots(database, "manga-1")
        database.replace_chapter_map("manga-1", "operator", own)
        database.replace_chapter_map("manga-1", "mangaupdates", OLD_MAP)

        # A source that is down must not bring the old work back either.
        fetcher.report = BoundaryReport(outcomes={"viz": outcome})
        if cleared_first:
            records, catalogue.records = catalogue.records, []
            await service.update_manual_correlations("manga-1", {"mangabaka": None})
            assert "mangabaka" not in stored(database)["external_ids"]
            catalogue.records = records
        catalogue.works[NEW] = RuntimeError("offline") if outcome == ERROR else []
        await service.update_manual_correlations("manga-1", {"mangabaka": NEW})
    finally:
        await service.stop()

    data = stored(database)
    assert data["external_ids"]["mangabaka"] == NEW
    for key in (
        "official_uncollected_chapters",
        "official_latest_chapter",
        "official_tracker",
        "english_volume_count",
        "volume_releases",
    ):
        assert not data.get(key), key
    assert list_slots(database, "manga-1") == []
    sources = {entry.source for entry in database.chapter_map("manga-1", raw=True)}
    assert sources == {"operator"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("outcome", "kept"), [(ERROR, True), (NONE, False)])
async def test_the_tracker_is_carried_over_only_when_it_did_not_answer(
    tmp_path: Path, outcome: str, kept: bool
):
    database, service, _catalogue, fetcher = build(tmp_path)
    try:
        await service.update_manual_correlations("manga-1", {"mangabaka": OLD})
        fetcher.report = BoundaryReport(outcomes={"viz": outcome})
        await service.enrich_series("manga-1", force=True)
    finally:
        await service.stop()
    assert bool(stored(database).get("official_tracker")) is kept
    # The dated editions of the same work stay in any case.
    assert list_slots(database, "manga-1")


@pytest.mark.asyncio
async def test_a_corrected_secondary_id_leaves_the_work_alone(tmp_path: Path):
    database, service, catalogue, fetcher = build(tmp_path)
    updates = CompleteFakeMetadataSource(
        [fake_record(number, source="mangaupdates") for number in ("5", "6")]
    )
    updates.name, updates.label = "mangaupdates", "MangaUpdates"
    service.sources.append(updates)
    try:
        await service.update_manual_correlations(
            "manga-1", {"mangabaka": OLD, "mangaupdates": "5"}
        )
        slots = list_slots(database, "manga-1")
        fetcher.report = BoundaryReport(outcomes={"viz": ERROR, "wikipedia": ERROR})
        catalogue.works[OLD] = RuntimeError("offline")
        await service.update_manual_correlations("manga-1", {"mangaupdates": "6"})
    finally:
        await service.stop()
    assert stored(database)["external_ids"]["mangaupdates"] == "6"
    assert stored(database)["official_uncollected_chapters"] == ["89", "90"]
    assert list_slots(database, "manga-1") == slots != []


@pytest.mark.asyncio
async def test_books_of_the_right_work_are_not_announced(tmp_path: Path):
    database, service, catalogue, fetcher = build(tmp_path)
    catalogue.works[NEW] = [work(str(n), "2020-01-01") for n in range(1, 12)]
    announced: list[list[str]] = []

    async def announce(_manga_id: str, numbers: list[str]) -> None:
        announced.append(numbers)

    service._announce_released = announce  # type: ignore[method-assign]
    try:
        await service.update_manual_correlations("manga-1", {"mangabaka": OLD})
        await service.update_manual_correlations("manga-1", {"mangabaka": NEW})
    finally:
        await service.stop()
    assert stored(database)["volume_releases"]["released_through"] == 11
    assert announced == [[], []]


@pytest.mark.asyncio
async def test_a_corrected_match_forgets_volume_records_but_not_a_chosen_cover(
    tmp_path: Path,
):
    database, service, _catalogue, _fetcher = build(tmp_path)
    try:
        await service.update_manual_correlations("manga-1", {"mangabaka": OLD})
        for key, source in (("1", "metron"), ("2", "upload")):
            database.save_volume_metadata(
                "manga-1", key, {"title": "Old issue", "artwork_source": source}
            )
            database.save_metadata_source_record(
                "manga-1",
                entity_type="issue",
                entity_key=key,
                source="metron",
                external_id=f"old-{key}",
                match_confidence=1.0,
                match_reason="",
                data={"issue_title": "Old issue"},
                raw={},
            )
        await service.update_manual_correlations("manga-1", {"mangabaka": NEW})
    finally:
        await service.stop()
    assert [row["volume_key"] for row in database.list_volume_metadata("manga-1")] == [
        "2"
    ]
    assert not [
        row
        for row in database.list_metadata_source_records("manga-1")
        if row["entity_type"] == "issue"
    ]


@pytest.mark.asyncio
async def test_the_library_lookup_follows_a_corrected_id(tmp_path: Path):
    database, service, _catalogue, _fetcher = build(tmp_path)
    try:
        await service.update_manual_correlations("manga-1", {"mangabaka": OLD})
        assert database.catalogue_identity_owners() == {OLD: "manga-1"}
        (row,) = (
            item
            for item in database.list_metadata_source_records("manga-1")
            if item["source"] == "mangabaka"
        )
        database.save_metadata_source_record(
            "manga-1",
            entity_type=row["entity_type"],
            entity_key="",
            source="mangabaka",
            external_id=NEW,
            match_confidence=1.0,
            match_reason="",
            data={},
            raw={},
        )
        assert database.catalogue_identity_owners() == {NEW: "manga-1"}
    finally:
        await service.stop()


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ({"mangabaka": "1"}, {"mangabaka": "2"}, True),
        ({"mangabaka": "1", "anilist": "5"}, {"mangabaka": "1", "anilist": "6"}, False),
        ({"anilist": "5"}, {"mangabaka": "1", "anilist": "6"}, True),
        ({"anilist": "5"}, {"mangabaka": "1"}, False),
        ({"metron": 7}, {"metron": "7"}, False),
        ({"mangabaka": "1", "metron": "7"}, {"mangabaka": "1", "metron": "8"}, True),
        (None, {"mangabaka": "1"}, False),
    ],
)
def test_the_most_trusted_shared_id_decides(before, after, expected):
    assert names_another_work(before, after) is expected
