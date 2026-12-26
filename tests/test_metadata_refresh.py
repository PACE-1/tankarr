"""What a scheduled refresh asks the catalogues again, and what it keeps."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import respx
from httpx import Response

from tankarr.config import Settings
from tankarr.database import Database
from tankarr.metadata.service import MetadataService
from tankarr.published_works import replace_works
from tankarr.release_slots import sync_slots
from tests.test_metadata import (
    CompleteFakeMetadataSource,
    FakeKomga,
    fake_record,
    image_bytes,
    seed,
)
from tests.test_published_works import work

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)


class Catalogue(CompleteFakeMetadataSource):
    offline = False

    async def search_series(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        if self.offline:
            raise RuntimeError("catalogue offline")
        return await super().search_series(query, limit)

    async def get_series(self, external_id: str) -> dict[str, Any]:
        if self.offline:
            raise RuntimeError("catalogue offline")
        return dict(await super().get_series(external_id))


def build(tmp_path: Path, source: Catalogue) -> tuple[Database, MetadataService]:
    settings = Settings(data_dir=tmp_path, library_dir=tmp_path / "library")
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    seed(database)
    return database, MetadataService(
        settings,
        database,
        FakeKomga(),  # type: ignore[arg-type]
        {},
        [source],
    )


def age_records(database: Database, hours: int) -> None:
    then = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    with database.connect() as connection:
        connection.execute("UPDATE metadata_source_record SET fetched_at=?", (then,))


def due(database: Database) -> bool:
    def before(hours: int) -> str:
        return (NOW - timedelta(hours=hours)).isoformat()

    return bool(
        database.list_manga_needing_metadata(
            before(168),
            ongoing_before=before(24),
            due_before=before(12),
            due_dates=("2026-12-23", "2026-12-27"),
        )
    )


@pytest.mark.parametrize(
    ("status", "book", "hours", "expected"),
    [
        ("ended", None, 160, False),
        ("ended", None, 170, True),
        ("ongoing", None, 23, False),
        ("ongoing", None, 25, True),
        ("hiatus", None, 25, True),
        (None, None, 25, True),
        ("ongoing", "2026-12-26", 11, False),
        ("ongoing", "2026-12-26", 13, True),
        ("ongoing", "2027-03-02", 13, False),
        ("ended", "2026-12-26", 13, True),
    ],
)
def test_refresh_deadline_follows_status_and_book_dates(
    tmp_path: Path, status, book, hours, expected
):
    database, _ = build(tmp_path, Catalogue([]))
    database.save_series_metadata(
        "manga-1",
        fake_record(status=status),
        artwork_path=None,
        artwork_sha256=None,
        artwork_media_type=None,
        source_status=[],
    )
    if book:
        replace_works(database, "manga-1", "1", [work("5", book)])
        sync_slots(database, "manga-1")
    with database.connect() as connection:
        connection.execute(
            "UPDATE series_metadata SET last_enriched_at=?",
            ((NOW - timedelta(hours=hours)).isoformat(),),
        )

    assert due(database) is expected


@pytest.mark.parametrize(("policy", "expected"), [(3, False), (None, True)])
def test_a_book_map_lookup_without_an_answer_is_repeated_the_next_day(
    tmp_path: Path, policy, expected
):
    database, _ = build(tmp_path, Catalogue([]))
    database.save_series_metadata(
        "manga-1",
        fake_record(
            status="ended",
            boundary_map={"policy": policy, "checked_at": NOW.isoformat()},
        ),
        artwork_path=None,
        artwork_sha256=None,
        artwork_media_type=None,
        source_status=[],
    )
    with database.connect() as connection:
        connection.execute(
            "UPDATE series_metadata SET last_enriched_at=?",
            ((NOW - timedelta(hours=25)).isoformat(),),
        )

    assert due(database) is expected


@pytest.mark.asyncio
async def test_exact_id_record_is_read_again_without_a_forced_refresh(tmp_path: Path):
    def record(volumes: int) -> dict[str, Any]:
        return fake_record("1", source="mangabaka", volume_count=volumes)

    source = Catalogue([record(3)])
    source.name = "mangabaka"
    database, service = build(tmp_path, source)
    try:
        await service.update_manual_correlations("manga-1", {"mangabaka": "1"})
        source.records = [record(4)]

        fresh = await service.enrich_series("manga-1", force=False)
        assert fresh["metadata"]["data"]["volume_count"] == 3

        age_records(database, 24)
        later = await service.enrich_series("manga-1", force=False)
        assert later["metadata"]["data"]["volume_count"] == 4
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_forced_refresh_keeps_records_while_the_catalogue_is_down(tmp_path: Path):
    source = Catalogue([fake_record(catalogue_scope="work")])
    database, service = build(tmp_path, source)
    try:
        await service.enrich_series("manga-1")
        source.offline = True
        for _ in range(2):
            result = await service.enrich_series("manga-1", force=True)
    finally:
        await service.stop()

    assert result["metadata"]["data"]["status"] == "ended"
    assert result["metadata"]["data"]["volume_count"] == 3
    assert result["metadata"]["source_status"][0]["state"] == "cached_error"
    assert "fake" in {
        record["source"] for record in database.list_metadata_source_records("manga-1")
    }


@pytest.mark.asyncio
@respx.mock
async def test_unchanged_series_cover_is_downloaded_once(tmp_path: Path):
    first = respx.get("https://cdn.mangaupdates.com/image/a.jpg").mock(
        return_value=Response(
            200,
            content=image_bytes((800, 1200)),
            headers={"content-type": "image/jpeg"},
        )
    )
    second = respx.get("https://cdn.mangaupdates.com/image/b.jpg").mock(
        return_value=Response(
            200,
            content=image_bytes((1200, 1800), color="blue"),
            headers={"content-type": "image/jpeg"},
        )
    )
    source = Catalogue(
        [
            fake_record(
                source="mangaupdates",
                catalogue_scope="work",
                cover={"url": "https://cdn.mangaupdates.com/image/a.jpg"},
            )
        ]
    )
    source.name = "mangaupdates"
    database, service = build(tmp_path, source)
    try:
        before = await service.enrich_series("manga-1")
        assert first.call_count == 1
        again = await service.enrich_series("manga-1", force=True)
        assert first.call_count == 1
        assert (
            again["metadata"]["artwork_sha256"] == before["metadata"]["artwork_sha256"]
        )

        source.records = [
            fake_record(
                source="mangaupdates",
                catalogue_scope="work",
                cover={"url": "https://cdn.mangaupdates.com/image/b.jpg"},
            )
        ]
        changed = await service.enrich_series("manga-1", force=True)
    finally:
        await service.stop()

    assert second.call_count == 1
    assert changed["metadata"]["artwork_sha256"] != before["metadata"]["artwork_sha256"]


class Volumes(Catalogue):
    name = "mangadex"
    label = "Volume covers"
    supports_series = False
    supports_volumes = True

    def __init__(self, count: int):
        super().__init__([])
        self.count = count

    async def list_volumes(self, series: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "source": "mangadex",
                "external_id": f"cover-{number}",
                "title": f"Volume {number}",
                "volume_number": str(number),
                "entity_kind": "volume",
                "cover": {"url": f"https://uploads.mangadex.org/covers/{number}.jpg"},
                "links": [],
                "raw": {},
            }
            for number in range(1, self.count + 1)
        ]


@pytest.mark.asyncio
@respx.mock
async def test_new_volume_gets_its_cover_and_known_ones_are_not_downloaded_again(
    tmp_path: Path,
):
    covers = respx.get(url__startswith="https://uploads.mangadex.org/covers/").mock(
        return_value=Response(
            200,
            content=image_bytes((800, 1200)),
            headers={"content-type": "image/jpeg"},
        )
    )
    source = Volumes(1)
    database, service = build(tmp_path, source)
    try:
        await service.enrich_series("manga-1", force=False)
        assert covers.call_count == 1

        source.count = 2
        age_records(database, 24)
        await service.enrich_series("manga-1", force=False)
    finally:
        await service.stop()

    assert covers.call_count == 2
    assert {
        item["volume_key"]: bool(item["artwork_sha256"])
        for item in database.list_volume_metadata("manga-1")
    } == {"1": True, "2": True}


class Notices:
    configured = True

    def __init__(self) -> None:
        self.sent: list[list[str]] = []

    async def volume_released(self, manga: dict, volumes: list[str]) -> bool:
        self.sent.append(volumes)
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected"), [("all", [["2"]]), ("future", [["2"]]), ("none", [])]
)
async def test_a_released_volume_is_announced_once_when_wanted(
    tmp_path: Path, monkeypatch, mode, expected
):
    # The real day: the series remembers when it was added.
    today = datetime.now(UTC).date()
    tomorrow = today + timedelta(days=1)
    monkeypatch.setattr("tankarr.release_slots.today_utc", lambda: today)
    monkeypatch.setattr("tankarr.metadata.service.today_utc", lambda: today)
    source = Catalogue(
        [fake_record(catalogue_scope="work", status="ongoing", volume_count=5)]
    )
    database, service = build(tmp_path, source)
    database.update_manga(
        "manga-1", {"series_unit_override": "volumes", "monitor_mode": mode}
    )
    # Only a book dated after the series was added is new for "future".
    with database.connect() as connection:
        connection.execute("UPDATE manga SET created_at=?", (NOW.isoformat(),))
    notices = Notices()
    service.notifier = notices  # type: ignore[assignment]
    works = [work("1", "2026-01-01"), work("2", tomorrow.isoformat())]
    replace_works(database, "manga-1", "1", works)
    try:
        # The first look at a series reports none of the books already out.
        await service.enrich_series("manga-1")
        await service.run_cycle()
        assert notices.sent == []

        today = tomorrow
        await service.run_cycle()
        await service.run_cycle()
        assert notices.sent == expected

        # A book the catalogue lists only once it is out is news as well.
        replace_works(
            database, "manga-1", "1", [*works, work("3", tomorrow.isoformat())]
        )
        await service.enrich_series("manga-1")
        assert notices.sent == [*expected, *([["3"]] if expected else [])]
    finally:
        await service.stop()
