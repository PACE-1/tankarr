from __future__ import annotations

from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.published_works import replace_works
from tankarr.release_calendar import calendar_entries
from tankarr.release_slots import sync_slots
from tests.test_published_works import work
from tests.test_release_slots import MUJINA, TODAY, library

YEAR = (date(2026, 1, 1), date(2027, 12, 31))


def wanted(*volumes: str, queued: str = "") -> list[dict]:
    return [
        {
            "manga": {"id": "m"},
            "chapters": [
                {
                    "volume": volume,
                    "chapter": None,
                    "queue_status": "queued" if volume == queued else None,
                }
                for volume in volumes
            ],
        }
    ]


def states(database, rows: list[dict]) -> dict[str, str]:
    return {
        item["volume"]: item["state"]
        for item in calendar_entries(database, *YEAR, rows, today=TODAY)
    }


def test_each_dated_volume_shows_its_state(tmp_path: Path, monkeypatch):
    database = library(
        tmp_path,
        [*MUJINA, work("6", "2027-03-16"), work("7", None)],
        volumes=7,
    )
    monkeypatch.setattr(
        "tankarr.release_calendar.load_series_units",
        lambda _database, _manga_id: {
            "books": [
                {"volume": "4", "owned": True},
                {"volume": "5", "owned": False},
            ]
        },
    )
    # 1 to 3 came out before the period; 7 has no date.
    assert states(database, wanted("5", "6")) == {
        "4": "imported",
        "5": "wanted",
        "6": "announced",
    }
    assert states(database, wanted("5", queued="5"))["5"] == "grabbed"
    # Out, but this series does not ask for it.
    assert states(database, [])["5"] == "released"


def test_other_editions_and_languages_are_left_out(tmp_path: Path):
    database = library(
        tmp_path,
        [
            work("1", "2026-05-01"),
            work("1", "2026-06-01", edition="Omnibus Edition"),
            work("2", "2026-07-01", language="fr"),
        ],
        volumes=2,
    )
    assert states(database, []) == {"1": "released"}


def test_calendar_endpoint(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        auth_required=False,
        monitor_enabled=False,
        metadata_enabled=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        database = app.state.database
        database.upsert_manga(
            {"id": "m", "provider": "local", "title": "Example"}, "en", "none"
        )
        replace_works(database, "m", "1", [work("9", "2999-01-15")])
        sync_slots(database, "m")
        response = client.get(
            "/api/calendar", params={"start": "2999-01-01", "end": "2999-01-31"}
        )
        assert response.status_code == 200
        assert response.json() == [
            {
                "manga_id": "m",
                "title": "Example",
                "volume": "9",
                "language": "en",
                "release_date": "2999-01-15",
                "state": "announced",
            }
        ]
        for start, end in (
            ("2026-02-01", "2026-01-01"),
            ("2026-01-01", "2028-01-01"),
            ("soon", "2026-01-01"),
        ):
            refused = client.get("/api/calendar", params={"start": start, "end": end})
            assert refused.status_code == 422
