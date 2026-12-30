from pathlib import Path

from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.metadata.comicvine import ComicVineMetadataSource, normalize_volume


def volume(identifier, name, issues, year="2015"):
    return {
        "id": identifier,
        "name": name,
        "count_of_issues": issues,
        "start_year": year,
        "publisher": {"name": "Marvel"},
        "deck": None,
        "description": "<p>Worlds collide.</p>",
        "image": {"original_url": f"https://comicvine.gamespot.com/a/{identifier}.jpg"},
    }


def make_app(tmp_path: Path, **extra):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        metadata_enabled=False,
        komga_link_enabled=False,
        **extra,
    )
    for directory in (settings.data_dir, settings.library_dir):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / ".tankarr-library-id").write_text("0123456789abcdef" * 2 + "\n")
    return create_app(settings)


def test_runs_carry_cover_and_description_and_the_exact_name_leads(
    tmp_path: Path, monkeypatch
):
    async def search(self, query, limit=10):
        return [
            normalize_volume(volume(1, "Secret Wars 2099", 5)),
            normalize_volume(volume(2, "Secret Wars", 9)),
            normalize_volume(volume(3, "Secret Wars", 0)),
        ]

    monkeypatch.setattr(ComicVineMetadataSource, "search_series", search)
    with TestClient(make_app(tmp_path, comicvine_api_key="key")) as client:
        runs = client.get("/api/search/comics?q=secret wars").json()["results"]
    assert [run["id"] for run in runs] == ["2", "1"]
    assert runs[0]["title"] == "Secret Wars (2015)"
    assert runs[0]["description"] == "Worlds collide."
    assert runs[0]["cover_url"].endswith("/2.jpg")


def test_without_a_key_no_comics_are_offered(tmp_path: Path):
    with TestClient(make_app(tmp_path)) as client:
        assert client.get("/api/search/comics?q=secret wars").json() == {"results": []}
