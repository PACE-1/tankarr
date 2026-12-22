from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.sabnzbd import SABnzbdError
from tankarr.torrents import TorrentManager
from tests.test_importer import provision_library_identity
from tests.test_torrents import (
    FakeMetadata,
    FakeQBitTorrent,
    FakeSAB,
    FakeService,
    ReviewingImporter,
    SearchableFakeProwlarr,
    release,
    seed,
    usenet_release,
)


def _prowlarr_item(base, *, info_hash, indexer="NZBgeek", indexer_id=7):
    return {
        **base,
        "info_hash": info_hash,
        "id": f"{indexer_id}-{info_hash}",
        "provider": "prowlarr",
        "provider_label": f"Prowlarr · {indexer}",
        "indexer": indexer,
        "indexer_id": indexer_id,
    }


def _manager(tmp_path, database, item, *, sab=None, qbit=None):
    content = tmp_path / "download"
    content.mkdir(exist_ok=True)
    return TorrentManager(
        database,
        FakeService(tmp_path),
        ReviewingImporter(),
        FakeMetadata(),
        SearchableFakeProwlarr(item),
        qbit or FakeQBitTorrent(content),
        sabnzbd=sab or FakeSAB(content),
    )


def _usenet_job(database, item):
    job = database.create_torrent_download("kamui", item)
    database.set_torrent_download_protocol(job["id"], "usenet")
    return database.get_torrent_download(job["id"])


def _database(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed(database)
    return database


@pytest.mark.asyncio
async def test_failed_usenet_release_stays_blocked_after_discard_and_on_other_indexers(
    tmp_path: Path,
):
    database = _database(tmp_path)
    failed = _prowlarr_item(usenet_release(), info_hash="a" * 40)
    sab = FakeSAB(tmp_path / "download")
    manager = _manager(tmp_path, database, failed, sab=sab)
    job = _usenet_job(database, failed)
    database.update_torrent_download(job["id"], status="queued", client_id="nzo_1")
    sab.state = {
        "where": "history",
        "status": "Failed",
        "fail_message": "Aborted, cannot be completed https://example.test/a?apikey=fixture-secret",
        "cat": "tankarr",
    }

    await manager.poll_once()
    assert database.get_torrent_download(job["id"])["status"] == "failed"
    assert "fixture-secret" not in database.get_torrent_download(job["id"])["message"]
    assert "fixture-secret" not in manager.release_blocklist()[0]["reason"]
    await manager.discard(job["id"], delete_files=False)

    # The same NZB, posted on another indexer: another GUID, same title and size.
    repost = _prowlarr_item(
        usenet_release(), info_hash="b" * 40, indexer="altHUB", indexer_id=9
    )
    manager.prowlarr = SearchableFakeProwlarr(repost)
    found = (await manager.search("kamui"))["results"][0]

    assert found["download"] is None
    assert "cannot be completed" in found["blocklisted"]["reason"]
    assert [row["info_hash"] for row in manager.release_blocklist()] == ["a" * 40]


@pytest.mark.asyncio
async def test_a_different_usenet_size_is_not_the_same_release(tmp_path: Path):
    database = _database(tmp_path)
    database.block_failed_release(
        _prowlarr_item(usenet_release(), info_hash="a" * 40), "SABnzbd: failed"
    )
    other = {
        **_prowlarr_item(usenet_release(), info_hash="b" * 40),
        "size_bytes": usenet_release()["size_bytes"] + 1,
    }
    manager = _manager(tmp_path, database, other)

    found = (await manager.search("kamui"))["results"][0]

    assert found["blocklisted"] is None


@pytest.mark.asyncio
async def test_a_dead_magnet_is_blocklisted_but_torrents_match_by_hash_only(
    tmp_path: Path,
):
    database = _database(tmp_path)
    dead = _prowlarr_item(release(), info_hash="c" * 40, indexer="Nyaa.si")
    job = database.create_torrent_download("kamui", dead)
    database.update_torrent_download(
        job["id"], metadata_since="2026-01-01T00:00:00+00:00"
    )
    qbit = FakeQBitTorrent(tmp_path / "download")
    qbit.current = {
        "hash": job["info_hash"],
        "category": "tankarr",
        "state": "metaDL",
        "progress": 0,
    }
    manager = _manager(tmp_path, database, dead, qbit=qbit)

    await manager.poll_once()
    database.delete_torrent_download(job["id"])
    found = (await manager.search("kamui"))["results"][0]
    assert "metadata" in found["blocklisted"]["reason"]

    # Another torrent with the same name is another swarm.
    manager.prowlarr = SearchableFakeProwlarr(
        _prowlarr_item(release(), info_hash="d" * 40, indexer="Nyaa.si")
    )
    assert (await manager.search("kamui"))["results"][0]["blocklisted"] is None


@pytest.mark.asyncio
async def test_manual_retry_removes_the_block(tmp_path: Path):
    database = _database(tmp_path)
    failed = _prowlarr_item(usenet_release(), info_hash="a" * 40)
    sab = FakeSAB(tmp_path / "download")
    manager = _manager(tmp_path, database, failed, sab=sab)
    job = _usenet_job(database, failed)
    database.update_torrent_download(
        job["id"], status="failed", client_id="nzo_1", message="SABnzbd: failed"
    )
    database.block_failed_release(job, "SABnzbd: failed")

    await manager.retry(job["id"])

    assert manager.release_blocklist() == []
    assert sab.added


def test_pickers_skip_blocklisted_releases():
    from tankarr.volume_hunt import pick_release
    from tankarr.wanted_recovery import pick_chapter_release

    volume = {
        **release(),
        "title": "The Legend of Kamui v01 (2025) (Digital)",
        "volume": "1",
        "download": None,
    }
    chapter = {
        **release(),
        "title": "The Legend of Kamui - Chapter 7 (Digital)",
        "volume": None,
        "chapter": "7",
        "size_bytes": 30_000_000,
        "download": None,
    }
    blocked = {"reason": "SABnzbd: failed", "created_at": "2026-12-13T00:00:00"}

    assert pick_release([volume], title="The Legend of Kamui", volume=1, publisher=None)
    assert (
        pick_release(
            [{**volume, "blocklisted": blocked}],
            title="The Legend of Kamui",
            volume=1,
            publisher=None,
        )
        is None
    )
    assert pick_chapter_release([chapter], title="The Legend of Kamui", chapter="7")[0]
    assert (
        pick_chapter_release(
            [{**chapter, "blocklisted": blocked}],
            title="The Legend of Kamui",
            chapter="7",
        )[0]
        is None
    )


def test_blocklist_api_lists_and_removes_entries(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        metadata_enabled=False,
    )
    provision_library_identity(settings)
    database = Database(settings.database_path)
    database.initialize()
    seed(database)
    post = {
        **usenet_release(),
        "manga_id": "kamui",
        "info_hash": "a" * 40,
        "title": "Kamui.Vol.1",
    }
    for item in (
        post,
        {**post, "info_hash": "b" * 40, "indexer": "altHUB", "title": "kamui vol 1"},
        {**post, "info_hash": "c" * 40, "size_bytes": post["size_bytes"] + 1},
        {**post, "info_hash": "d" * 40, "protocol": "torrent"},
    ):
        database.block_failed_release(item, "SABnzbd: failed")

    with TestClient(create_app(settings)) as client:
        listed = client.get("/api/release-blocklist")
        removed = client.delete(f"/api/release-blocklist/{'a' * 40}")
        missing = client.delete(f"/api/release-blocklist/{'a' * 40}")
        after = client.get("/api/release-blocklist")

    assert listed.status_code == 200
    assert listed.json()[0]["reason"] == "SABnzbd: failed"
    assert removed.status_code == 204
    assert missing.status_code == 404
    assert {row["info_hash"] for row in after.json()} == {"c" * 40, "d" * 40}
    assert not database.failed_release_blocks([post])


@pytest.mark.asyncio
async def test_refused_retry_keeps_the_block(tmp_path: Path):
    database = _database(tmp_path)
    failed = _prowlarr_item(usenet_release(), info_hash="a" * 40)
    sab = FakeSAB(tmp_path / "download")
    sab.configured = False
    manager = _manager(tmp_path, database, failed, sab=sab)
    job = _usenet_job(database, failed)
    database.update_torrent_download(job["id"], status="failed")
    database.block_failed_release(job, "failed")
    with pytest.raises(SABnzbdError, match="not configured"):
        await manager.retry(job["id"])
    assert database.failed_release_blocks([failed])


@pytest.mark.parametrize(
    ("title", "other"), [("斗罗大陆 1", "斗破苍穹 1"), ("...", "...")]
)
def test_unrelated_or_empty_title_keys_do_not_link_posts(tmp_path: Path, title, other):
    database = _database(tmp_path)
    post = {**usenet_release(), "title": title, "info_hash": "a" * 40}
    database.block_failed_release(post, "failed")
    assert not database.failed_release_blocks(
        [{**post, "title": other, "info_hash": "b" * 40}]
    )


def test_upgrade_backs_up_before_creating_release_blocklist(tmp_path: Path):
    database = _database(tmp_path)
    with database.connect() as connection:
        connection.execute("DROP TABLE release_blocklist")
        connection.execute("PRAGMA user_version=13")
    backups = []

    def backup():
        with database.connect() as connection:
            backups.append(
                connection.execute(
                    "SELECT name FROM sqlite_master WHERE name='release_blocklist'"
                ).fetchone()
            )

    database.initialize(before_migration=backup)
    database.initialize(before_migration=backup)
    assert backups == [None]
    assert database.list_release_blocklist() == []
