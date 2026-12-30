from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.metadata.gcd import GrandComicsDatabase, comic_runs


def row(identifier, name, issues, year=2015, country="us", language="en"):
    return {
        "id": identifier,
        "name": name,
        "issue_count": issues,
        "year_began": year,
        "year_ended": year,
        "country": country,
        "language": language,
        "publisher": {"name": "Marvel"},
        "publishing_format": "limited series",
    }


ROWS = [
    row(1, "Deadpool's Secret Secret Wars", 4),
    row(2, "Secret Wars", 1, year=2005),
    row(3, "Secret Wars", 9),
    row(4, "Marvel Super-Heroes Secret Wars", 12, year=1984),
    row(5, "Secret Wars", 9, country="mx", language="es"),
    row(6, "Secret Wars 2099", 5),
    row(7, "Secret Wars", 0),
]


def test_the_runs_of_that_name_lead_and_other_languages_are_left_out():
    runs = comic_runs(ROWS, "secret wars", frozenset({"en"}))
    assert [run["id"] for run in runs][:3] == ["gcd:3", "gcd:2", "gcd:4"]
    assert {"gcd:5", "gcd:7"}.isdisjoint(run["id"] for run in runs)
    assert runs[0]["title"] == "Secret Wars (2015)"
    assert runs[0]["issue_count"] == 9


@pytest.mark.asyncio
async def test_a_repeated_search_is_not_asked_again():
    source = GrandComicsDatabase()
    answer = type("Answer", (), {"json": lambda self: {"results": ROWS, "next": None}})
    source.api.request = AsyncMock(return_value=answer())
    await source.search("Secret Wars", frozenset({"en"}))
    await source.search("secret  wars", frozenset({"en"}))
    assert source.api.request.await_count == 1
    await source.aclose()


def test_a_run_already_added_is_offered_for_opening(tmp_path: Path, monkeypatch):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        metadata_enabled=False,
        komga_link_enabled=False,
    )
    for directory in (settings.data_dir, settings.library_dir):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / ".tankarr-library-id").write_text("0123456789abcdef" * 2 + "\n")

    async def search(self, query, languages):
        return comic_runs(ROWS, query, frozenset({"en"}))

    monkeypatch.setattr(GrandComicsDatabase, "search", search)
    with TestClient(create_app(settings)) as client:
        first = client.get("/api/search/comics?q=secret wars").json()["results"][0]
        assert first["library_manga_id"] is None
        added = client.post(
            "/api/manga/manual",
            json={
                "title": first["title"],
                "year": first["year"],
                "work_type": "Comic",
                "original_language": "en",
                "language": "en",
                "expected_unit": "issues",
                "expected_book_count": first["issue_count"],
                "status": "ended",
            },
        )
        assert added.status_code == 201, added.text
        again = client.get("/api/search/comics?q=secret wars").json()["results"][0]
        assert again["library_manga_id"] == added.json()["id"]
