"""History pages finished chapter jobs and releases on the server."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.database import Database
from tests.test_importer import provision_library_identity
from tests.test_torrents import release


def _client(tmp_path: Path) -> tuple[TestClient, Database]:
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        auth_required=False,
        monitor_enabled=False,
        metadata_enabled=False,
    )
    provision_library_identity(settings)
    database = Database(settings.database_path)
    database.initialize()
    for manga_id, title in (("ten", "Series 10"), ("two", "Sérié 2")):
        database.upsert_manga(
            {
                "id": manga_id,
                "provider": "local",
                "title": title,
                "description": "",
                "cover_url": None,
                "authors": [],
                "original_language": "ja",
                "available_languages": ["en"],
            },
            "en",
            "none",
        )
    return TestClient(create_app(settings)), database


def _jobs(database: Database, manga_id: str, count: int) -> None:
    database.upsert_chapters(
        manga_id,
        [
            {
                "id": f"{manga_id}-{number}",
                "volume": None,
                "chapter": str(number),
                "title": "",
                "language": "en",
                "provider": "mangadex",
                "groups": [],
                "publish_at": None,
                "source_url": f"https://example.test/{number}",
            }
            for number in range(1, count + 1)
        ],
    )
    with database.connect() as connection:
        connection.executemany(
            "INSERT INTO download_job (manga_id, chapter_id, requested_language, "
            "status, progress, message, created_at, updated_at) "
            "VALUES (?, ?, 'en', 'completed', 1, 'done', ?, ?)",
            [
                (manga_id, f"{manga_id}-{number}", stamp, stamp)
                for number in range(1, count + 1)
                for stamp in [f"2026-01-02T00:{number // 60:02}:{number % 60:02}"]
            ],
        )


def _torrent(database: Database, manga_id: str, digit: str, status: str) -> int:
    item = {**release(), "info_hash": digit * 40, "title": f"Pack {digit}"}
    item.update(id=f"1-{digit * 40}", provider="prowlarr", indexer="Example")
    download = database.create_torrent_download(manga_id, item)
    database.update_torrent_download(download["id"], status=status)
    return int(download["id"])


def test_an_old_failure_stays_findable_behind_many_downloads(tmp_path: Path):
    client, database = _client(tmp_path)
    _jobs(database, "ten", 620)
    with database.connect() as connection:
        connection.execute(
            "UPDATE download_job SET status='failed', message='Page missing', "
            "updated_at='2026-01-01' WHERE chapter_id='ten-1'"
        )

    first = client.get("/api/history", params={"limit": 20}).json()
    assert (first["total"], len(first["records"])) == (620, 20)
    assert first["counts"] == {"completed": 619, "failed": 1}

    failed = client.get("/api/history", params={"state": "failed"}).json()
    assert [row["job"]["chapter_id"] for row in failed["records"]] == ["ten-1"]
    assert failed["counts"]["completed"] == 619
    found = client.get("/api/history", params={"q": "page MISSING"}).json()
    assert found["total"] == 1
    last = client.get("/api/history", params={"offset": 600, "limit": 20}).json()
    assert last["records"][-1]["job"]["chapter_id"] == "ten-1"


def test_history_merges_releases_and_sorts_by_natural_title(tmp_path: Path):
    client, database = _client(tmp_path)
    _jobs(database, "ten", 1)
    failed = _torrent(database, "two", "a", "failed")
    review = _torrent(database, "two", "b", "review")
    _torrent(database, "two", "c", "downloading")

    page = client.get(
        "/api/history", params={"sort": "series", "descending": False}
    ).json()
    assert page["series"] == ["Sérié 2", "Series 10"]
    assert [row["kind"] for row in page["records"]] == ["torrent", "torrent", "job"]
    assert {row["torrent"]["id"] for row in page["records"][:2]} == {failed, review}
    assert "torrent_url" not in page["records"][0]["torrent"]
    assert page["counts"] == {"completed": 1, "failed": 2}
    # Accents and case do not matter, as in the rest of the interface.
    assert client.get("/api/history", params={"q": "SERIE 2"}).json()["total"] == 2
    assert client.get("/api/history", params={"sort": "nope"}).status_code == 422


def test_torrents_can_be_read_past_one_page(tmp_path: Path):
    client, database = _client(tmp_path)
    ids = [_torrent(database, "two", digit, "failed") for digit in "abc"]
    newest = client.get("/api/torrents", params={"limit": 2}).json()
    rest = client.get(
        "/api/torrents", params={"limit": 2, "before_id": newest[-1]["id"]}
    ).json()
    assert [row["id"] for row in [*newest, *rest]] == ids[::-1]


def test_the_whole_blocklist_can_be_cleared(tmp_path: Path):
    client, database = _client(tmp_path)
    for digit in "ab":
        database.block_failed_release(
            {**release(), "manga_id": "two", "info_hash": digit * 40}, "failed"
        )
    assert client.get("/api/release-blocklist").json()[0]["manga_title"] == "Sérié 2"
    with client:
        assert client.delete("/api/release-blocklist").json() == {"removed": 2}
    assert client.get("/api/release-blocklist").json() == []


def test_every_order_and_filter_counts_the_same_rows(tmp_path: Path):
    _, database = _client(tmp_path)
    _jobs(database, "ten", 5)
    _torrent(database, "two", "a", "failed")
    _torrent(database, "two", "b", "imported")

    by_date = database.list_history()
    by_series = database.list_history(sort="series")
    searched = database.list_history(query="e")

    def keys(page):
        return {(row["kind"], row[row["kind"]]["id"]) for row in page["records"]}

    assert keys(by_date) == keys(by_series) == keys(searched)
    assert by_date["total"] == by_series["total"] == searched["total"] == 7
    failed = database.list_history(state="failed")
    assert (failed["total"], len(failed["records"])) == (1, 1)
    stamps = [row[row["kind"]]["updated_at"] for row in by_date["records"]]
    assert stamps == sorted(stamps, reverse=True)


def test_queue_and_history_say_which_series_are_comics(tmp_path: Path):
    client, database = _client(tmp_path)
    _jobs(database, "ten", 1)
    _torrent(database, "two", "a", "imported")

    def comics() -> dict[str, bool]:
        records = database.list_history()["records"]
        rows = [record[record["kind"]] for record in records]
        return {row["manga_id"]: row["manga_is_comic"] for row in rows}

    assert comics() == {"ten": False, "two": False}
    database.update_manga("two", {"category_override": "comic"})
    assert comics() == {"ten": False, "two": True}
    assert client.get("/api/torrents").json()[0]["manga_is_comic"] is True
    # The catalogue can say so as well.
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO series_metadata (manga_id, data_json, last_enriched_at) "
            "VALUES ('ten', '{\"content_kind\": \"comic\"}', '2026-01-01')"
        )
    assert comics() == {"ten": True, "two": True}


def test_the_books_of_a_collected_run_are_told_from_issues(tmp_path: Path):
    client, database = _client(tmp_path)
    _jobs(database, "ten", 1)
    _torrent(database, "two", "a", "imported")
    database.add_match_review(
        "two",
        kind="release",
        provider="prowlarr",
        candidate_id="c",
        title="Series 2 v02 (2026)",
        source_name=None,
        source_url=None,
        confidence=0.6,
        reason="which run?",
        payload={"chapter": "2"},
    )

    def books() -> set[tuple[str, bool]]:
        records = database.list_history()["records"]
        rows = [record[record["kind"]] for record in records]
        rows.extend(database.list_match_reviews())
        rows.extend(client.get("/api/torrents").json())
        return {(row["manga_id"], row["manga_is_collected"]) for row in rows}

    metadata = {"content_kind": "comic", "external_ids": {"comicvine": "7"}}
    for manga_id in ("ten", "two"):
        with database.connect() as connection:
            connection.execute(
                "INSERT INTO series_metadata (manga_id, data_json, last_enriched_at) "
                "VALUES (?, ?, '2026-01-01')",
                (manga_id, json.dumps(metadata)),
            )
    assert books() == {("ten", False), ("two", False)}
    listing = {"source": "comicvine", "external_id": "7", "issue_count": 2}
    facts = {"numbers": ["1", "2"], "collected": True}
    database.save_issue_listing("two", **listing, dates={}, facts=facts)
    assert books() == {("ten", False), ("two", True)}
    # A run that turns out to be single issues after all.
    facts["collected"] = False
    database.save_issue_listing("two", **listing, dates={}, facts=facts)
    assert books() == {("ten", False), ("two", False)}
