"""Chapters the publisher has released become Wanted before a source lists them."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tankarr.chapter_mapping import build_chapter_index
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.service import TankarrService


def manga(**changes) -> dict:
    return {
        "id": "m",
        "title": "Example",
        "status": "ongoing",
        "preferred_language": "en",
        "monitor_mode": "all",
        **changes,
    }


def metadata(*uncollected: str, language: str = "en", **changes) -> dict:
    return {
        "status": "ongoing",
        "latest_release_chapter": 40,
        "official_uncollected_chapters": list(uncollected),
        "official_tracker": {"source": "viz", "language": language},
        **changes,
    }


def release(chapter: str, **changes) -> dict:
    return {
        "id": f"c{chapter}",
        "volume": None,
        "chapter": chapter,
        "release_unit": "chapter",
        "provider": "mangadex",
        "language": "en",
        "title": "",
        "pages": 20,
        "downloaded": True,
        "monitored": True,
        **changes,
    }


def missing(series: dict, data: dict, releases: list[dict]) -> dict[str, bool]:
    """Expected chapters without a file, and whether they are monitored."""

    return {
        slot["chapter"]: slot["monitored"]
        for slot in build_chapter_index(series, data, releases)["slots"]
        if slot["chapter"] and slot["expected"] and not slot["downloaded"]
    }


OWNED = [release(str(number)) for number in range(1, 11)]


def test_whole_and_decimal_official_chapters_are_missing():
    found = missing(manga(), metadata("10", "11", "12"), OWNED)
    assert found == {"11": True, "12": True}

    decimals = [release(label) for label in ("7.1", "7.2", "8.1", "8.2", "8.3")]
    found = missing(manga(status="hiatus"), metadata("8.3", "8.4", "9.1"), decimals)
    assert found == {"8.4": True, "9.1": True}


@pytest.mark.parametrize(
    ("mode", "newer", "older"),
    [
        ("all", True, True),
        ("future", True, False),
        ("existing", False, True),
        ("none", False, False),
    ],
)
def test_the_monitor_mode_decides_new_and_old_official_chapters(mode, newer, older):
    # Choosing "future" leaves the known releases unmonitored.
    known = {"monitored": mode in {"all", "existing"}}
    owned = [release(str(number), **known) for number in (1, 2, 3, 5)]
    found = missing(manga(monitor_mode=mode), metadata("4", "5", "6"), owned)
    assert found == {"4": older, "6": newer}


@pytest.mark.parametrize("mode", ["future", "existing"])
def test_a_late_chapter_out_of_order_does_not_move_where_future_begins(mode):
    known = [release(str(n), monitored=mode == "existing") for n in range(1, 11)]
    late = release("13", monitored=mode == "future")
    found = missing(
        manga(monitor_mode=mode), metadata("11", "12", "13"), [*known, late]
    )
    assert found == {"11": mode == "future", "12": mode == "future"}


def test_an_official_part_of_a_chapter_already_numbered_is_not_missing():
    assert missing(manga(), metadata("9.1", "9.2"), OWNED) == {}


@pytest.mark.parametrize(
    ("series", "data"),
    [
        (manga(), metadata("11", language="fr")),
        (manga(status="completed"), metadata("11", status="completed")),
        (
            manga(expected_count_override=10, expected_count_unit_override="chapter"),
            metadata("11"),
        ),
        # The original edition's newest chapter is not this edition's.
        (manga(), metadata()),
    ],
    ids=["other-language", "ended", "operator-total", "original-edition-only"],
)
def test_nothing_else_opens_a_future_slot(series, data):
    assert missing(series, data, OWNED) == {}


def test_a_series_without_any_chapter_is_not_filled_from_the_publisher():
    assert missing(manga(), metadata("11", "12"), []) == {}


@pytest.mark.parametrize("mode", ["all", "future"])
def test_official_chapters_reach_the_wanted_list(tmp_path, mode):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {"id": "m", "title": "Example", "status": "ongoing", "provider": "mangadex"},
        "en",
        mode,
    )
    database.upsert_chapters(
        "m",
        [
            {
                **release(number),
                "groups": [],
                "source_url": "",
                "publish_at": "2025-01-01T00:00:00+00:00",
            }
            for number in ("1", "2")
        ],
    )
    with database.connect() as connection:
        connection.execute(
            "UPDATE chapter_release SET downloaded=1, library_path='/x/' || id"
        )
    database.configure_monitor_mode("m", mode)
    database.save_series_metadata(
        "m",
        metadata("2", "3", "4"),
        artwork_path=None,
        artwork_sha256=None,
        artwork_media_type=None,
        source_status={},
    )
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = TankarrService(settings, database, {}, SimpleNamespace())
    (entry,) = service.list_wanted()
    assert [row["chapter"] for row in entry["chapters"]] == ["3", "4"]
    assert all(row["provider"] == "expected" for row in entry["chapters"])
