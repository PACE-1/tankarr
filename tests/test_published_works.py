from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from tankarr.config import Settings
from tankarr.database import Database
from tankarr.metadata.book_boundaries import SKIPPED, BookBoundaryFetcher
from tankarr.metadata.mangabaka import MangaBakaMetadataSource
from tankarr.metadata.service import MetadataService
from tankarr.published_works import (
    UPCOMING_CHECKED_KEY,
    edition_kind,
    language_code,
    list_works,
    released_volume_count,
    replace_works,
    works_due,
)

API = "https://api.mangabaka.org/v1"


def work(
    number: str,
    released: str | None,
    *,
    edition: str = "Standard Edition",
    medium: str = "paperback",
    language: str = "en",
    series: int = 377,
    count_type: str = "main",
) -> dict:
    """The fields Tankarr reads from a work, shaped like the API's answer."""

    return {
        "id": f"{series}-{edition}-{medium}-{language}-{count_type}-{number}",
        "series_id": series,
        "count_type": count_type,
        "release_date": released,
        "sequence_string": number,
        "identifiers": [{"id": "978-1-9747-4999-7", "name": "isbn"}],
        "links": [{"type": "publisher", "link": "https://publisher.example/book"}],
        "collections": [
            {
                "id": f"{series}-{edition}-{medium}-{language}",
                "title": "ONE PIECE",
                "language": {"iso": language, "language": language},
                "publisher": {"name": "SHONEN JUMP"},
                "edition": {"name": edition},
                "type": "volume",
                "medium": medium,
            }
        ],
    }


def answer(works: list[dict], *, more: bool = False) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "status": 200,
            "data": works,
            "pagination": {"next": f"{API}/next" if more else None},
        },
    )


@pytest.fixture
def database(tmp_path: Path) -> Database:
    database = Database(tmp_path / "tankarr.db")
    database.initialize()
    database.upsert_manga(
        {"id": "m1", "provider": "local", "title": "ONE PIECE"}, "en", "none"
    )
    return database


def service_for(tmp_path: Path, database: Database, **values) -> MetadataService:
    settings = Settings(data_dir=tmp_path, library_dir=tmp_path / "library", **values)
    source = MangaBakaMetadataSource(settings)
    source.api.limiter.interval = 0
    source.api.max_attempts = 1
    return MetadataService(settings, database, None, {}, [source])


def test_editions_of_the_same_number_stay_apart(database: Database):
    replace_works(
        database,
        "m1",
        "377",
        [
            work("37", "2006-01-01"),
            work("37", "2010-01-01", medium="digital"),
            work("37", "2027-01-12", edition="Omnibus Edition"),
            work("5", "2026-12-08", edition="Box Set Edition"),
            work("1", "2020-01-01", count_type="extra"),
            work("38", None, language="fr"),
            work("39", "2020-01-01", language="unknown"),
        ],
    )

    rows = list_works(database, "m1")
    assert {
        (row["number"], row["edition"], row["medium"], row["language"]) for row in rows
    } == {
        ("37", "single", "print", "en"),
        ("37", "single", "digital", "en"),
        ("37", "omnibus", "print", "en"),
        ("5", "box_set", "print", "en"),
        ("1", "other", "print", "en"),
        ("38", "single", "print", "fr"),
    }
    first = next(row for row in rows if row["edition"] == "omnibus")
    assert first["publisher"] == "SHONEN JUMP"
    assert first["release_date"] == "2027-01-12"
    assert first["isbn"] == "9781974749997"
    assert next(row for row in rows if row["language"] == "fr")["release_date"] is None


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Standard Edition", "single"),
        ("Omnibus Edition", "omnibus"),
        ("3-in-1 Edition", "omnibus"),
        ("Box Set Edition", "box_set"),
        ("Complete Edition", "other"),
        (None, "other"),
    ],
)
def test_edition_kind(name: str | None, kind: str):
    assert edition_kind(name) == kind


def test_language_codes_follow_tankarr():
    assert language_code("zh-Hant") == "zh-hk"
    assert language_code("pt-br") == "pt-br"
    assert language_code("unknown") == ""


def test_only_single_volumes_on_sale_count(database: Database):
    replace_works(
        database,
        "m1",
        "377",
        [
            work("112", "2026-08-04"),
            work("113", "2026-12-01"),
            work("114", "2027-03-02"),
            work("115", None),
            work("200", "2020-01-01", edition="Omnibus Edition"),
            work("120", "2020-01-01", language="fr"),
        ],
    )
    assert released_volume_count(database, "m1", "en", date(2026, 12, 25)) == 113
    assert released_volume_count(database, "m1", "en", date(2027, 3, 2)) == 114
    assert released_volume_count(database, "m1", "de", date(2026, 12, 25)) is None


def test_a_complete_answer_replaces_the_previous_one(database: Database):
    replace_works(database, "m1", "377", [work("1", None), work("2", None)])
    replace_works(database, "m1", "377", [work("2", "2026-01-01")])
    assert [
        (row["number"], row["release_date"]) for row in list_works(database, "m1")
    ] == [("2", "2026-01-01")]


def test_editions_are_asked_for_once_a_day_per_identity(database: Database):
    assert works_due(database, "m1", "377")
    replace_works(database, "m1", "377", [])
    now = datetime.now(UTC)
    assert not works_due(database, "m1", "377", now)
    assert works_due(database, "m1", "999", now)
    assert works_due(database, "m1", "377", now + timedelta(hours=25))


@pytest.mark.asyncio
@respx.mock
async def test_client_reads_every_page(tmp_path: Path, database: Database):
    route = respx.get(f"{API}/series/377/works")
    route.side_effect = [
        answer([work("1", None)], more=True),
        answer([work("2", None)]),
    ]
    service = service_for(tmp_path, database)
    try:
        await service._refresh_published_works(
            "m1", [{"source": "mangabaka", "external_id": "377"}], force=False
        )
        # Asked again in the same day: answered by the stored editions.
        await service._refresh_published_works(
            "m1", [{"source": "mangabaka", "external_id": "377"}], force=False
        )
    finally:
        await service.stop()
    assert [dict(call.request.url.params)["page"] for call in route.calls] == ["1", "2"]
    assert [row["number"] for row in list_works(database, "m1")] == ["1", "2"]


@pytest.mark.asyncio
@respx.mock
async def test_a_failed_page_keeps_the_stored_editions(
    tmp_path: Path, database: Database
):
    replace_works(database, "m1", "377", [work("1", None), work("2", None)])
    respx.get(f"{API}/series/377/works").side_effect = [
        answer([work("1", None)], more=True),
        httpx.Response(503),
    ]
    service = service_for(tmp_path, database)
    try:
        await service._refresh_published_works(
            "m1", [{"source": "mangabaka", "external_id": "377"}], force=True
        )
    finally:
        await service.stop()
    assert [row["number"] for row in list_works(database, "m1")] == ["1", "2"]


@pytest.mark.asyncio
@respx.mock
async def test_the_daily_list_adds_only_followed_series(
    tmp_path: Path, database: Database
):
    replace_works(database, "m1", "377", [work("113", "2026-12-01")])
    route = respx.get(f"{API}/works/upcoming").mock(
        return_value=answer(
            [work("114", "2027-03-02"), work("8", "2026-12-29", series=5)]
        )
    )
    service = service_for(tmp_path, database)
    try:
        await service.refresh_upcoming_works()
        await service.refresh_upcoming_works()
    finally:
        await service.stop()
    assert route.call_count == 1
    assert database.get_setting(UPCOMING_CHECKED_KEY)
    assert [row["number"] for row in list_works(database, "m1")] == ["113", "114"]


@pytest.mark.asyncio
@respx.mock
async def test_a_series_matched_before_the_upgrade_gets_its_editions(
    tmp_path: Path, database: Database
):
    database.save_metadata_source_record(
        "m1",
        entity_type="work",
        entity_key="",
        source="mangabaka",
        external_id="377",
        match_confidence=1.0,
        match_reason="",
        data={"title": "ONE PIECE"},
        raw={},
    )
    respx.get(f"{API}/works/upcoming").mock(return_value=answer([]))
    respx.get(f"{API}/series/377/works").mock(
        return_value=answer([work("113", "2026-12-01")])
    )
    service = service_for(tmp_path, database)
    try:
        await service.refresh_upcoming_works()
    finally:
        await service.stop()
    assert [row["number"] for row in list_works(database, "m1")] == ["113"]


@pytest.mark.asyncio
async def test_viz_can_be_switched_off(tmp_path: Path):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError("VIZ was asked although it is off")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        fetcher = BookBoundaryFetcher(
            Settings(data_dir=tmp_path, viz_enabled=False), viz_client=client
        )
        report = await fetcher.fetch_report(
            {
                "title": "Mujina into the Deep",
                "volume_count": 1,
                "official_links": [
                    {
                        "url": "https://www.viz.com/vizmanga/chapters/mujina",
                        "language": "en",
                    }
                ],
            }
        )
    assert report.tracker is None
    assert report.outcomes["viz"] == SKIPPED


def test_a_version_16_database_gains_the_tables(tmp_path: Path):
    path = tmp_path / "tankarr.db"
    Database(path).initialize()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE published_work")
        connection.execute("DROP TABLE published_work_check")
        connection.execute("PRAGMA user_version=16")
    database = Database(path)
    database.initialize()
    assert list_works(database, "m1") == []
