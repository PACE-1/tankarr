"""Volumes are wanted from the day they are on sale in the managed language.

The three works are the catalogue's answers of 2026-12-25, reduced to numbers
and dates.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from tankarr.config import Settings
from tankarr.database import Database
from tankarr.published_works import replace_works
from tankarr.release_slots import (
    VolumeGate,
    list_slots,
    refresh_volume_releases,
    slot_state,
    sync_slots,
)
from tankarr.series_units import load_series_units
from tankarr.service import TankarrService
from tests.test_published_works import work

TODAY = date(2026, 12, 25)
ONE_PIECE = [
    *(work(str(number), "2020-01-01") for number in range(1, 113)),
    work("113", "2026-12-01"),
    work("114", "2027-03-02"),
    work("37", "2027-01-12", edition="Omnibus Edition"),
    work("5", "2026-12-08", edition="Box Set Edition"),
]
MUJINA = [
    work("1", "2025-02-18"),
    work("2", "2025-05-20"),
    work("3", "2025-12-16"),
    work("4", "2026-05-19"),
    work("5", "2026-12-15"),
    work("5", "2026-12-15", medium="digital"),
]
CHAINSAW_MAN = [
    *(work(str(number), "2020-10-06") for number in range(1, 22)),
    work("22", "2026-10-13"),
    work("23", "2027-02-02"),
]


def library(
    tmp_path: Path,
    works: list[dict],
    *,
    volumes: int,
    status: str = "ongoing",
    language: str = "en",
    mode: str = "all",
    today: date = TODAY,
    **metadata,
) -> Database:
    database = Database(tmp_path / "tankarr.db")
    database.initialize()
    database.upsert_manga(
        {"id": "m", "provider": "local", "title": "Example", "status": status},
        language,
        mode,
    )
    database.update_manga("m", {"series_unit_override": "volumes"})
    database.save_series_metadata(
        "m",
        {"status": status, "volume_count": volumes, **metadata},
        artwork_path=None,
        artwork_sha256=None,
        artwork_media_type=None,
        source_status=[],
    )
    replace_works(database, "m", "1", works)
    sync_slots(database, "m")
    refresh_volume_releases(database, today)
    return database


def wanted(tmp_path: Path, database: Database) -> list[int]:
    service = TankarrService(
        Settings(data_dir=tmp_path, library_dir=tmp_path / "library"),
        database,
        {},
        SimpleNamespace(),
    )
    return [
        int(row["volume"])
        for entry in service.list_wanted()
        for row in entry["chapters"]
    ]


def book(database: Database, volume: str) -> dict:
    books = load_series_units(database, "m")["books"]
    return next(item for item in books if item["volume"] == volume)


@pytest.mark.parametrize(
    ("works", "volumes", "status", "last"),
    [
        (ONE_PIECE, 116, "ongoing", 113),
        (MUJINA, 6, "hiatus", 5),
        # Finished in Japan with 24 books; 22 are out in English.
        (CHAINSAW_MAN, 24, "ended", 22),
    ],
    ids=["one-piece", "mujina", "chainsaw-man"],
)
def test_only_books_on_sale_are_wanted(tmp_path, works, volumes, status, last):
    database = library(tmp_path, works, volumes=volumes, status=status)
    assert wanted(tmp_path, database) == list(range(1, last + 1))


def test_a_coming_book_is_announced_then_wanted_on_its_day(tmp_path: Path):
    database = library(tmp_path, CHAINSAW_MAN, volumes=24, status="ended")
    coming = book(database, "23")
    assert (coming["status"], coming["release_date"]) == ("announced", "2027-02-02")
    assert not coming["expected"]
    assert not coming["catalogue_only"]
    unknown = book(database, "24")
    assert (unknown["status"], unknown["release_date"]) == ("catalogue", None)

    assert refresh_volume_releases(database, date(2027, 2, 1)) == {}
    assert refresh_volume_releases(database, date(2027, 2, 2)) == {"m": ["23"]}
    assert book(database, "23")["status"] == "missing"
    assert wanted(tmp_path, database)[-1] == 23


def test_the_day_of_release_refreshes_a_cached_wanted_list(tmp_path: Path):
    database = library(tmp_path, CHAINSAW_MAN, volumes=24, status="ended")
    service = TankarrService(
        Settings(data_dir=tmp_path, library_dir=tmp_path / "library"),
        database,
        {},
        SimpleNamespace(),
    )
    before = database.manga_revision("m")
    assert len(service.list_wanted()[0]["chapters"]) == 22
    refresh_volume_releases(database, date(2027, 2, 2))
    assert len(service.list_wanted()[0]["chapters"]) == 23
    assert database.manga_revision("m") != before


def test_an_offered_book_waits_for_its_date_but_not_for_a_listing(tmp_path: Path):
    database = library(tmp_path, CHAINSAW_MAN, volumes=24, status="ended")
    database.upsert_chapters(
        "m",
        [
            {
                "id": f"v{volume}",
                "volume": volume,
                "chapter": None,
                "title": "",
                "language": "en",
                "provider": "suwayomi",
                "source_name": "Example",
                "groups": [],
                "publish_at": "2026-01-01T00:00:00+00:00",
                "source_url": "",
            }
            for volume in ("23", "24")
        ],
    )
    explain: dict[str, list[str]] = {}
    queued = database.preferred_missing_releases("m", explain=explain)
    assert [row["volume"] for row in queued] == ["24"]
    assert "Not released yet in this language" in explain["v23"]
    assert wanted(tmp_path, database) == [*range(1, 23), 24]


def test_another_language_keeps_its_own_dates(tmp_path: Path):
    works = [*CHAINSAW_MAN, work("1", "2027-01-01", language="fr")]
    database = library(tmp_path, works, volumes=24, status="ended", language="fr")
    assert wanted(tmp_path, database) == []
    # No Italian edition is listed: its dates are unknown, the count decides.
    database.update_manga("m", {"preferred_language": "it"})
    refresh_volume_releases(database, TODAY)
    assert wanted(tmp_path, database) == list(range(1, 25))
    assert book(database, "3")["release_date"] is None


def test_a_language_change_never_applies_the_old_dates(tmp_path: Path):
    database = library(tmp_path, CHAINSAW_MAN, volumes=24, status="ended")
    database.update_manga("m", {"preferred_language": "it"})
    assert len(wanted(tmp_path, database)) == 24


def test_future_mode_asks_only_for_books_out_after_the_series_was_added(
    tmp_path: Path,
):
    database = library(tmp_path, MUJINA, volumes=6, mode="future")
    with database.connect() as connection:
        connection.execute("UPDATE manga SET created_at='2026-06-01T00:00:00+00:00'")
    assert wanted(tmp_path, database) == [5]


def test_a_complete_edition_note_outweighs_a_short_list(tmp_path: Path):
    database = library(
        tmp_path,
        MUJINA,
        volumes=12,
        status="ended",
        managed_edition={"note": "10 Volumes - Complete", "complete": True},
    )
    metadata = database.get_series_metadata("m")["data"]
    gate = VolumeGate(database.get_manga("m"), metadata)
    assert not gate.withheld(10)
    assert gate.withheld(11)


def test_the_publisher_page_gives_releases_without_dates(tmp_path: Path):
    database = library(
        tmp_path,
        [work("1", "2025-02-18")],
        volumes=6,
        official_tracker={"source": "viz", "language": "en", "volume_count": 2},
        official_uncollected_chapters=["9.1"],
    )
    rows = {
        (row["unit"], row["number"]): (
            row["release_date"],
            row["date_source"],
            row["confidence"],
        )
        for row in list_slots(database, "m")
    }
    assert rows == {
        ("volume", "1"): ("2025-02-18", "mangabaka", "exact"),
        ("volume", "2"): (None, "viz", "released"),
        ("chapter", "9.1"): (None, "viz", "released"),
    }


def test_a_work_of_one_book_is_volume_one(tmp_path: Path):
    database = library(tmp_path, [work("0", "2026-12-29")], volumes=1, status="ended")
    assert [row["number"] for row in list_slots(database, "m")] == ["1"]
    assert wanted(tmp_path, database) == []


def test_a_slot_keeps_the_day_it_was_first_seen(tmp_path: Path):
    database = library(tmp_path, [work("1", None)], volumes=1)
    first = list_slots(database, "m")[0]
    replace_works(database, "m", "1", [work("1", "2027-01-01")])
    sync_slots(database, "m")
    second = list_slots(database, "m")[0]
    assert second["release_date"] == "2027-01-01"
    assert second["first_seen_at"] == first["first_seen_at"]
    assert second["confidence"] == "exact"


@pytest.mark.parametrize(
    ("release_date", "confidence", "facts", "state"),
    [
        ("2026-12-26", "exact", {}, "announced"),
        ("2026-12-26", "exact", {"wanted": True}, "announced"),
        ("2026-12-26", "exact", {"imported": True}, "imported"),
        ("2026-12-25", "exact", {}, "released"),
        ("2026-12-25", "exact", {"wanted": True}, "wanted"),
        ("2026-12-25", "exact", {"wanted": True, "grabbed": True}, "grabbed"),
        (None, "released", {}, "released"),
        (None, "unknown", {}, "unknown"),
    ],
)
def test_state_follows_the_date_and_the_library(release_date, confidence, facts, state):
    assert slot_state(release_date, confidence, today=TODAY, **facts) == state


def test_the_english_edition_note_does_not_set_another_languages_shelf(
    tmp_path: Path,
):
    """A French series with ten books out wanted 34: the note on the complete
    English edition was read for every language."""

    database = library(
        tmp_path,
        [work(str(number), "2024-01-01", language="fr") for number in range(1, 11)],
        volumes=34,
        status="ended",
        language="fr",
        managed_edition={"note": "34 Volumes - Complete", "complete": True},
    )
    metadata = database.get_series_metadata("m")["data"]
    gate = VolumeGate(database.get_manga("m"), metadata)
    assert gate.released_through == 10
    assert gate.withheld(11)
    assert wanted(tmp_path, database) == list(range(1, 11))
