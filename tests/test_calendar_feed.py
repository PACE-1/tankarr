"""The calendar feed: its own key opens this one address and nothing else."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.logs import redact_secrets
from tankarr.release_calendar import icalendar

LOGIN = ("fixture-user", "correct horse battery staple")
FEED = "/api/calendar.ics"


def client_for(tmp_path: Path) -> TestClient:
    return TestClient(
        create_app(
            Settings(
                data_dir=tmp_path / "data",
                library_dir=tmp_path / "library",
                auth_method="basic",
                auth_username=LOGIN[0],
                auth_password=LOGIN[1],
                monitor_enabled=False,
                metadata_enabled=False,
            )
        )
    )


def test_the_feed_is_off_until_the_owner_turns_it_on(tmp_path: Path):
    client = client_for(tmp_path)
    assert not (tmp_path / "data" / "calendar-feed-key").exists()
    assert client.get(FEED, params={"key": "0" * 64}).status_code == 401
    assert client.get("/api/calendar/feed").status_code == 401
    assert client.post("/api/calendar/feed").status_code == 401
    assert client.get("/api/calendar/feed", auth=LOGIN).json() == {"key": None}
    assert client.get(FEED, auth=LOGIN).status_code == 404


def test_the_feed_key_opens_only_the_feed(tmp_path: Path):
    client = client_for(tmp_path)
    created = client.post("/api/calendar/feed", auth=LOGIN)
    key = created.json()["key"]
    assert len(key) == 64
    assert created.headers["cache-control"] == "no-store"
    path = tmp_path / "data" / "calendar-feed-key"
    assert path.stat().st_mode & 0o777 == 0o600

    feed = client.get(FEED, params={"key": key})
    assert feed.status_code == 200
    assert feed.headers["content-type"].startswith("text/calendar")
    assert feed.text.startswith("BEGIN:VCALENDAR\r\n")

    # Not in a header, not on another path, not for a change.
    assert client.get(FEED, headers={"X-Api-Key": key}).status_code == 401
    assert client.get("/api/manga", params={"key": key}).status_code == 401
    assert client.get("/api/manga", headers={"X-Api-Key": key}).status_code == 401
    assert client.get("/api/calendar/feed", params={"key": key}).status_code == 401
    assert client.delete("/api/calendar/feed", params={"key": key}).status_code == 401
    assert client.post(FEED, params={"key": key}).status_code == 401
    # The full API key does not belong in an address either.
    full = client.get("/api/auth/api-key", auth=LOGIN).json()["api_key"]
    assert full != key
    assert client.get(FEED, params={"key": full}).status_code == 401


def test_a_new_key_or_turning_it_off_retires_the_old_address(tmp_path: Path):
    client = client_for(tmp_path)
    old = client.post("/api/calendar/feed", auth=LOGIN).json()["key"]
    new = client.post("/api/calendar/feed", auth=LOGIN).json()["key"]
    assert new != old
    assert client.get(FEED, params={"key": old}).status_code == 401
    assert client.get(FEED, params={"key": new}).status_code == 200
    assert client.delete("/api/calendar/feed", auth=LOGIN).json() == {"key": None}
    assert client.get(FEED, params={"key": new}).status_code == 401


def test_wrong_keys_are_slowed_down_without_locking_the_login(tmp_path: Path):
    client = client_for(tmp_path)
    client.post("/api/calendar/feed", auth=LOGIN)
    answers = [
        client.get(FEED, params={"key": "0" * 64}).status_code for _ in range(12)
    ]
    assert answers[0] == 401
    assert answers[-1] == 429
    assert client.get("/api/manga", auth=LOGIN).status_code == 200


def test_the_key_never_reaches_the_access_log():
    assert "f" * 64 not in redact_secrets(f"{FEED}?key={'f' * 64}")


def test_events_are_all_day_escaped_and_folded():
    title = "Émigré, the; long \\ title " * 4
    entry = {
        "manga_id": "m",
        "title": title,
        "volume": "5",
        "language": "en",
        "release_date": "2026-12-31",
        "state": "announced",
    }
    now = datetime(2026, 12, 25, 8, tzinfo=UTC)
    text = icalendar([entry], now=now)
    assert "DTSTART;VALUE=DATE:20261231\r\n" in text
    assert "DTEND;VALUE=DATE:20270101\r\n" in text
    assert "DTSTAMP:20261225T080000Z\r\n" in text
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    unfolded = text.replace("\r\n ", "")
    assert "SUMMARY:Émigré\\, the\; long \\\\ title Émigré" in unfolded
    assert unfolded.count("SUMMARY") == 1
    # A leaked address must not tell what is owned.
    for state in ("announced", "missing", "owned"):
        assert state not in icalendar([{**entry, "state": state}], now=now).lower()
    assert "DESCRIPTION" not in unfolded

    def uid(value: str) -> str:
        return next(line for line in value.split("\r\n") if line.startswith("UID:"))

    moved = icalendar([{**entry, "release_date": "2027-01-15"}], now=now)
    assert uid(moved) == uid(text)
    injected = icalendar([{**entry, "title": "A\r\nEND:VCALENDAR"}], now=now)
    assert injected.count("\r\nEND:VCALENDAR") == 1
