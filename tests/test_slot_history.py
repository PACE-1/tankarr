"""The history of a book or chapter, whichever way a download went."""

import pytest

from tankarr.database import Database
from tankarr.release_decision import SeriesWanted, judge_slots
from tankarr.slot_history import record_judgements, slot_history


@pytest.fixture
def database(tmp_path):
    database = Database(tmp_path / "db.sqlite3")
    database.initialize()
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO manga (id, title, provider, preferred_language, source_url, "
            "created_at, updated_at) VALUES ('m', 'River Birds', 'local', 'en', '', "
            "'2026-01-01', '2026-01-01')"
        )
    return database


def release(name: str, number: int, **extra):
    return {
        "id": name,
        "provider": "prowlarr",
        "info_hash": f"{number:040x}",
        "title": name,
        "category": "Comics",
        "indexer": "Fixture Indexer",
        "source_url": "",
        "download_ref": "http://indexer.test/x",
        **extra,
    }


def add_file(database, key: str, *, provider: str = "upload", **slot) -> None:
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO chapter_release (id, manga_id, volume, chapter, title, "
            "language, provider, source_url, downloaded, first_seen_at, updated_at) "
            "VALUES (?, 'm', ?, ?, ?, 'en', ?, '', 1, '2099-01-01', '2099-01-01')",
            (key, slot.get("volume"), slot.get("chapter"), key, provider),
        )


def events(database, **slot):
    return [
        (item["event"], item["release_title"], item["detail"])
        for item in slot_history(database, "m", **slot)
    ]


def test_a_download_is_followed_from_grab_to_failure_to_the_next_file(database):
    job = database.create_torrent_download("m", release("A v03", 1, volume="3"))
    database.update_torrent_download(job["id"], status="downloading")
    database.update_torrent_download(job["id"], status="failed", message="No peers")
    # Progress notes on a failed job are not another failure.
    database.update_torrent_download(job["id"], status="failed", message="again")
    database.create_torrent_download("m", release("B v03", 2, volume="3"))
    add_file(database, "B v03", volume="3")
    assert events(database, volume="3") == [
        ("imported", "B v03", ""),
        ("grabbed", "B v03", ""),
        ("failed", "A v03", "No peers"),
        ("grabbed", "A v03", ""),
    ]
    assert events(database, volume="4") == []


def test_a_copy_that_joins_an_owned_one_is_an_upgrade(database):
    add_file(database, "old", chapter="12")
    add_file(database, "new", chapter="12")
    add_file(database, "book", volume="12")
    assert events(database, chapter="12.0")[0][0] == "upgraded"
    assert events(database, volume="12") == [("imported", "book", "")]


def test_a_pack_and_a_slot_learned_later_reach_the_right_items(database):
    database.create_torrent_download("m", release("Pack", 1, volume="1-4"))
    job = database.create_torrent_download("m", release("River Birds", 2))
    database.update_torrent_download(job["id"], volume_hint="9")
    assert events(database, volume="3") == [("grabbed", "Pack", "")]
    assert events(database, volume="9") == [("grabbed", "River Birds", "")]
    assert events(database, chapter="3") == []


def test_the_files_a_library_already_had_are_not_events(database):
    add_file(database, "mine", provider="local", volume="1")
    add_file(database, "adopted", provider="adopted", volume="1")
    assert events(database, volume="1") == []


def test_a_search_records_only_what_names_the_slot_and_counts_repeats(database):
    wanted = SeriesWanted(
        manga_id="m",
        titles=("River Birds",),
        volumes=frozenset({2, 3}),
        chapters=frozenset({"40"}),
    )
    found = [
        release("River Birds v03 (Digital)", 1, protocol="usenet"),
        release("River Birds v02 (Digital)", 2, protocol="torrent", seeders=0),
        release("River Birds c040", 3, protocol="usenet"),
        release("River Birds v01 (Digital)", 4, protocol="usenet"),
        release("Other Birds v03", 5, protocol="usenet"),
    ]
    for _ in range(2):
        record_judgements(database, "m", judge_slots(found, wanted))
    assert events(database, volume="3") == [("found", "River Birds v03 (Digital)", "")]
    assert events(database, volume="2") == [
        ("rejected", "River Birds v02 (Digital)", "no seeders")
    ]
    assert events(database, chapter="40") == [("found", "River Birds c040", "")]
    assert events(database, volume="1") == []
    assert slot_history(database, "m", volume="3")[0]["times"] == 2


def test_a_database_from_before_gains_the_history(database):
    with database.connect() as connection:
        connection.execute("DROP TABLE slot_event")
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND name LIKE 'slot_event%'"
        ).fetchall():
            connection.execute(f"DROP TRIGGER {name}")
        connection.execute("PRAGMA user_version=16")
    database.initialize()
    add_file(database, "new", volume="1")
    assert events(database, volume="1") == [("imported", "new", "")]
