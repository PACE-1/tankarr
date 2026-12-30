"""A local fault or an outage never costs a good release its place."""

from __future__ import annotations

import asyncio
import errno
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from tankarr.database import Database
from tankarr.failures import (
    LOCAL,
    RELEASE,
    SERVICE,
    LibraryRootUnavailable,
    LibraryUnavailable,
    failure_scope,
    stored_failure_blames_no_release,
)
from tankarr.providers.base import ProviderRequestError
from tankarr.sabnzbd import SABnzbdError
from tankarr.service import TankarrService
from tankarr.volume_hunt import pick_release
from tankarr.wanted_recovery import pick_chapter_release
from tankarr.worker import DownloadWorker
from tests.test_deletion import (
    PageProvider,
    RecordingKomga,
    chapter,
    make_service,
    manga,
)
from tests.test_library_roots import add_folder
from tests.test_release_blocklist import _database, _manager, _prowlarr_item
from tests.test_suwayomi import BASE_URL
from tests.test_suwayomi import provider as suwayomi
from tests.test_torrents import (
    FakeQBitTorrent,
    FakeSAB,
    SuccessfulImporter,
    release,
    usenet_release,
)

LOCAL_FAULTS = [
    OSError(errno.ENOSPC, "No space left on device"),
    LibraryUnavailable("Library identity marker is missing"),
    sqlite3.OperationalError("database is locked"),
]


def download_fixture(tmp_path: Path, provider=None):
    """One series with two queued chapters, and a second source for the first."""

    database, base, _ = make_service(tmp_path)
    service = TankarrService(
        base.settings, database, provider or PageProvider(), RecordingKomga()
    )
    database.upsert_manga(manga(), "en", "all")
    chapters = [chapter("one", "1"), chapter("one-mirror", "1"), chapter("two", "2")]
    for item in chapters:
        item["provider"] = "mirror" if item["id"] == "one-mirror" else "suwayomi"
    database.upsert_chapters("manga-1", chapters)
    jobs = [database.create_job("manga-1", item, "en") for item in ("one", "two")]
    return database, service, jobs


def ledger_rows(database: Database, table: str) -> int:
    with database.connect() as connection:
        return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def make_due(database: Database, job_id: int) -> None:
    database.update_job(job_id, next_retry_at=0)
    with database.connect() as connection:
        connection.execute("DELETE FROM source_circuit")


# -- direct downloads ---------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", LOCAL_FAULTS, ids=["disk", "library", "database"])
async def test_a_local_fault_pauses_downloads_and_blames_nobody(
    tmp_path: Path, monkeypatch, fault
):
    database, service, (job, _) = download_fixture(tmp_path)

    def fail(*_args, **_kwargs):
        raise fault

    monkeypatch.setattr("tankarr.service_downloads.install_atomically", fail)
    await service.process_download_job(job["id"])

    assert database.get_job(job["id"])["status"] == "queued"
    assert await service.failover_failed_release(job["id"]) == []
    assert database.blocked_releases("manga-1") == {}
    assert ledger_rows(database, "source_failure") == 0
    assert ledger_rows(database, "source_health") == 0
    paused = service.local_fault()
    assert paused["paused"] is True
    assert str(fault.args[-1]) in paused["detail"]

    monkeypatch.undo()
    await service.process_download_job(job["id"])
    assert database.get_job(job["id"])["status"] == "completed"
    assert service.local_fault() is None


@pytest.mark.asyncio
async def test_the_worker_starts_nothing_while_a_local_fault_lasts(
    tmp_path: Path, monkeypatch
):
    database, service, (first, second) = download_fixture(tmp_path)
    started: list[int] = []
    process = service.process_download_job

    async def record(job_id):
        started.append(job_id)
        await process(job_id)

    def disk_full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(service, "process_download_job", record)
    with monkeypatch.context() as patched:
        patched.setattr("tankarr.service_downloads.install_atomically", disk_full)
        worker = DownloadWorker(database, service)
        monkeypatch.setattr(worker, "_pipeline_depth", lambda: 1)
        await worker.start()
        try:
            await asyncio.sleep(3)
            assert started == [first["id"]]
            assert worker.status()["local_fault"]["paused"] is True
        finally:
            await worker.stop()
    assert {database.get_job(job["id"])["status"] for job in (first, second)} == {
        "queued"
    }

    service.clear_local_fault()
    await worker.start()
    try:
        async with asyncio.timeout(10):
            while database.get_job(second["id"])["status"] != "completed":
                await asyncio.sleep(0.05)
    finally:
        await worker.stop()
    assert database.get_job(first["id"])["status"] == "completed"


@pytest.mark.asyncio
async def test_a_job_that_a_locked_database_could_not_record_is_requeued(
    tmp_path: Path, monkeypatch
):
    database, service, (job, _) = download_fixture(tmp_path)

    escaped = asyncio.Event()

    async def escape(job_id):
        database.update_job(job_id, status="importing")
        escaped.set()
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(service, "process_download_job", escape)
    worker = DownloadWorker(database, service)
    monkeypatch.setattr(worker, "_pipeline_depth", lambda: 1)
    await worker.start()
    try:
        async with asyncio.timeout(5):
            await escaped.wait()
            while database.get_job(job["id"])["status"] != "queued":
                await asyncio.sleep(0.02)
        assert service.local_fault() is not None
    finally:
        await worker.stop()


@pytest.mark.asyncio
async def test_a_fault_of_one_file_backs_off_and_then_asks_for_review(
    tmp_path: Path, monkeypatch
):
    database, service, (job, later) = download_fixture(tmp_path)

    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr("tankarr.service_downloads.install_atomically", denied)
    delays = []
    for _attempt in range(service.LOCAL_ATTEMPTS - 1):
        make_due(database, job["id"])
        await service.process_download_job(job["id"])
        waiting = database.get_job(job["id"])
        assert waiting["status"] == "queued"
        delays.append(waiting["next_retry_at"] - datetime.now(UTC).timestamp())
        # The later chapter of the series does not wait for this one.
        assert [row["id"] for row in database.list_queued_job_heads()] == [later["id"]]
    assert delays == sorted(delays) and delays[0] > 50
    assert service.local_fault() is None

    make_due(database, job["id"])
    await service.process_download_job(job["id"])
    review = database.get_job(job["id"])
    assert (review["status"], review["failure_scope"]) == ("failed", "review")
    assert await service.failover_failed_release(job["id"]) == []
    assert database.blocked_releases("manga-1") == {}
    # Automation leaves the release alone until somebody answers.
    with pytest.raises(ValueError, match="needs review"):
        database.create_job("manga-1", "one", "en")

    monkeypatch.undo()
    database.retry_job(job["id"])
    await service.process_download_job(job["id"])
    assert database.get_job(job["id"])["status"] == "completed"


@pytest.mark.asyncio
async def test_a_foreign_file_at_the_library_name_needs_review_at_once(tmp_path: Path):
    from tankarr.naming import final_library_path

    database, service, (job, _) = download_fixture(tmp_path)
    foreign = final_library_path(
        service.settings.library_dir, manga(), chapter("one", "1")
    )
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"somebody else's file")

    await service.process_download_job(job["id"])

    review = database.get_job(job["id"])
    assert (review["status"], review["failure_scope"]) == ("failed", "review")
    assert await service.failover_failed_release(job["id"]) == []
    assert database.blocked_releases("manga-1") == {}
    assert foreign.read_bytes() == b"somebody else's file"


@pytest.mark.asyncio
async def test_an_import_that_cannot_be_finished_backs_off_then_needs_review(
    tmp_path: Path, monkeypatch
):
    database, service, (job, later) = download_fixture(tmp_path)

    def cannot_rename(*_args, **_kwargs):
        raise FileExistsError("Refusing to overwrite standardized library file")

    monkeypatch.setattr(service, "_organize_imported_chapter_locked", cannot_rename)
    for attempt in range(1, service.LOCAL_ATTEMPTS + 1):
        make_due(database, job["id"])
        await service.process_download_job(job["id"])
        current = database.get_job(job["id"])
        if attempt < service.LOCAL_ATTEMPTS:
            assert current["status"] == "queued"
            assert current["next_retry_at"] > datetime.now(UTC).timestamp()
        assert [row["id"] for row in database.list_queued_job_heads()] == [later["id"]]
    assert (current["status"], current["failure_scope"]) == ("failed", "review")
    assert Path(current["planned_path"]).is_file()
    assert database.get_chapter("one")["downloaded"] is True
    assert database.prune_recovered_failures() == 0

    monkeypatch.undo()
    database.retry_job(job["id"])
    await service.process_download_job(job["id"])
    assert database.get_job(job["id"])["status"] == "completed"


@pytest.mark.asyncio
async def test_source_retries_do_not_use_up_the_attempts_to_finish_an_import(
    tmp_path: Path, monkeypatch
):
    database, service, (job, _) = download_fixture(tmp_path)
    database.update_job(job["id"], retry_count=3, failure_scope="service")

    def cannot_rename(*_args, **_kwargs):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(service, "_organize_imported_chapter_locked", cannot_rename)
    await service.process_download_job(job["id"])

    waiting = database.get_job(job["id"])
    assert (waiting["status"], waiting["retry_count"]) == ("queued", 1)


@pytest.mark.asyncio
async def test_a_restart_retries_a_local_fault_at_once(tmp_path: Path):
    database, _service, (job, _) = download_fixture(tmp_path)
    later = datetime.now(UTC).timestamp() + 600
    database.update_job(job["id"], failure_scope="local", next_retry_at=later)
    database.initialize()
    assert database.get_job(job["id"])["next_retry_at"] == 0


# -- sources ------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("message", "temporary"),
    [
        ("HTTP error 503", True),
        ("java.net.SocketTimeoutException: timeout", True),
        ("Unable to resolve host 'site.test': No address associated", True),
        ("Failed to bypass Cloudflare", True),
        ("Chapter 503 not found", False),
        ("HTTP error 404", False),
    ],
)
async def test_a_source_outage_in_graphql_is_temporary(message: str, temporary: bool):
    respx.post(f"{BASE_URL}/api/graphql").mock(
        return_value=httpx.Response(
            200, json={"data": None, "errors": [{"message": message}]}
        )
    )
    client = suwayomi()
    try:
        with pytest.raises(ProviderRequestError) as caught:
            await client.search("Example", "en")
    finally:
        await client.aclose()
    assert failure_scope(caught.value) == (SERVICE if temporary else RELEASE)


def test_a_damaged_page_is_the_release_and_a_disk_error_is_not():
    assert failure_scope(OSError("image file is truncated")) == RELEASE
    assert failure_scope(ValueError("Archive contains no images")) == RELEASE
    assert failure_scope(OSError(errno.EIO, "Input/output error")) == LOCAL
    assert failure_scope(TimeoutError()) == SERVICE


@pytest.mark.asyncio
async def test_only_the_block_of_a_refused_request_expires(tmp_path: Path, monkeypatch):
    class Refusing(PageProvider):
        async def download_pages(self, *_args, **_kwargs):
            raise ProviderRequestError("The source returned no pages")

    database, service, (job, _) = download_fixture(tmp_path, Refusing())
    await service.process_download_job(job["id"])
    replacements = await service.failover_failed_release(job["id"])
    assert [item["chapter_id"] for item in replacements] == ["one-mirror"]
    database.block_release("two", reason="DegradedPagesError: unreadable")
    await service.create_missing_download_jobs("manga-1")
    assert set(database.blocked_releases("manga-1")) == {"one", "two"}

    in_eight_days = datetime.now(UTC) + timedelta(days=8)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return in_eight_days.astimezone(tz)

    monkeypatch.setattr("tankarr.database.datetime", Later)
    await service.create_missing_download_jobs("manga-1")
    assert set(database.blocked_releases("manga-1")) == {"two"}


# -- the one-time repair ------------------------------------------------------


def test_wrong_blocks_are_cleared_exactly_once(tmp_path: Path):
    database, _service, _jobs = download_fixture(tmp_path)
    wrong = "OSError: [Errno 28] No space left on device"
    database.block_release("one", reason=wrong)
    database.block_release("one-mirror", reason="DegradedPagesError: Example strips")
    database.block_release("two", reason="ValueError: Archive contains no images")
    with database.connect() as connection:
        connection.execute("PRAGMA user_version=15")

    database.initialize()
    assert set(database.blocked_releases("manga-1")) == {"one-mirror", "two"}

    database.block_release("one", reason=wrong)
    database.initialize()
    assert "one" in database.blocked_releases("manga-1")


@pytest.mark.parametrize(
    ("reason", "wrong"),
    [
        ("LibraryUnavailable: Library identity marker is missing", True),
        ("OperationalError: database is locked", True),
        ("PermissionError: [Errno 13] Permission denied", True),
        ("ConnectTimeout: ", True),
        ("ProviderRequestError: Suwayomi GraphQL request failed: HTTP error 503", True),
        ("SABnzbd: Unpacking failed, write error or disk is full?", True),
        ("SABnzbd: Aborted, cannot be completed", False),
        ("ProviderRequestError: Suwayomi GraphQL request failed: no pages", False),
        ("ProviderRequestError: Suwayomi returned no pages for chapter 503", False),
        ("OSError: image file is truncated", False),
        ("OperationalError: no such column: x", False),
        ("Unreadable pages: disk is full of strips", False),
        ("", False),
    ],
)
def test_only_a_clear_reason_counts_as_a_wrong_block(reason: str, wrong: bool):
    assert stored_failure_blames_no_release(reason) is wrong


# -- torrents and Usenet ------------------------------------------------------


def picked(results: list[dict]) -> dict | None:
    return pick_release(results, title="The Legend of Kamui", volume=1, publisher=None)


def torrent_item() -> dict:
    return _prowlarr_item(
        {**release(), "title": "The Legend of Kamui v01 (Digital)", "volume": "1"},
        info_hash=release()["info_hash"],
        indexer="Nyaa.si",
    )


def age(database: Database, job_id: int, **delta) -> None:
    with database.connect() as connection:
        connection.execute(
            "UPDATE torrent_download SET updated_at=? WHERE id=?",
            ((datetime.now(UTC) - timedelta(**delta)).isoformat(), job_id),
        )


@pytest.mark.asyncio
async def test_an_unreachable_client_hides_a_release_only_for_a_while(tmp_path: Path):
    database = _database(tmp_path)
    qbit = FakeQBitTorrent(tmp_path / "download")

    async def unreachable(_info_hash):
        raise httpx.ConnectError("connection refused")

    qbit.torrent_info = unreachable
    item = torrent_item()
    manager = _manager(tmp_path, database, item, qbit=qbit)

    for attempt in range(1, 4):
        results = (await manager.search("kamui"))["results"]
        assert picked(results), attempt
        with pytest.raises(httpx.ConnectError):
            await manager.grab("kamui", "prowlarr", item["id"])
        # Not again within the same pass.
        results = (await manager.search("kamui"))["results"]
        assert picked(results) is None
        (job,) = database.list_torrent_downloads()
        assert job.get("failure_count") == attempt
        age(database, job["id"], hours=5)

    # The cap is reached: from now on once a week.
    assert picked((await manager.search("kamui"))["results"]) is None
    age(database, job["id"], days=8)
    assert picked((await manager.search("kamui"))["results"])

    await_retry = database.retry_torrent_download(job["id"])
    assert await_retry["failure_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["removed", "refused", "corrupt"])
async def test_a_release_with_a_real_verdict_stays_hidden(tmp_path: Path, state: str):
    database = _database(tmp_path)
    item = torrent_item()
    qbit = FakeQBitTorrent(tmp_path / "download")
    manager = _manager(tmp_path, database, item, qbit=qbit)
    job = database.create_torrent_download("kamui", item)
    if state == "removed":
        database.update_torrent_download(job["id"], qbit_state="downloading")
        await manager.poll_once()
    elif state == "refused":
        await manager._refuse_import(job, tmp_path, "Import refused: wrong language")
    else:

        async def corrupt(*_args, **_kwargs):
            raise ValueError("Archive contains no images")

        manager.importer.import_torrent_download = corrupt
        with pytest.raises(ValueError):
            await manager._import(job, {}, confirm_language=False)
    assert database.get_torrent_download(job["id"])["status"] == "failed"
    age(database, job["id"], days=30)
    assert picked((await manager.search("kamui"))["results"]) is None


@pytest.mark.asyncio
async def test_a_restart_during_the_handover_is_not_a_removal_by_hand(tmp_path: Path):
    database = _database(tmp_path)
    item = torrent_item()
    manager = _manager(
        tmp_path, database, item, qbit=FakeQBitTorrent(tmp_path / "download")
    )
    job = database.create_torrent_download("kamui", item)
    database.initialize()  # restart while "adding"

    await manager.poll_once()

    assert database.get_torrent_download(job["id"])["status"] == "failed"
    age(database, job["id"], hours=2)
    assert picked((await manager.search("kamui"))["results"])


@pytest.mark.asyncio
async def test_an_nzb_that_sabnzbd_may_have_taken_is_not_sent_twice(tmp_path: Path):
    database = _database(tmp_path)
    item = _prowlarr_item(
        {**usenet_release(), "title": "The Legend of Kamui v01 (Digital)"},
        info_hash="a" * 40,
    )
    sab = FakeSAB(tmp_path / "download")

    async def no_answer(*_args, **_kwargs):
        try:
            raise httpx.ReadTimeout("no answer")
        except httpx.HTTPError as exc:
            raise SABnzbdError(str(exc)) from None

    sab.add_nzb_url = no_answer
    manager = _manager(tmp_path, database, item, sab=sab)
    await manager.search("kamui")
    with pytest.raises(SABnzbdError):
        await manager.grab("kamui", "prowlarr", item["id"])
    (job,) = database.list_torrent_downloads()
    age(database, job["id"], days=30)
    assert picked((await manager.search("kamui"))["results"]) is None


@pytest.mark.asyncio
async def test_a_full_disk_in_sabnzbd_does_not_blocklist_the_release(tmp_path: Path):
    database = _database(tmp_path)
    item = _prowlarr_item(usenet_release(), info_hash="a" * 40)
    sab = FakeSAB(tmp_path / "download")
    manager = _manager(tmp_path, database, item, sab=sab)
    job = database.create_torrent_download("kamui", item)
    database.set_torrent_download_protocol(job["id"], "usenet")
    database.update_torrent_download(job["id"], status="queued", client_id="nzo_1")
    sab.state = {
        "where": "history",
        "status": "Failed",
        "fail_message": "Unpacking failed, write error or disk is full?",
        "cat": "tankarr",
    }

    await manager.poll_once()

    assert manager.release_blocklist() == []
    failed = database.get_torrent_download(job["id"])
    assert (failed["status"], failed["failure_scope"]) == ("failed", "local")


@pytest.mark.asyncio
async def test_a_failed_indexer_download_is_notified_once(tmp_path: Path):
    """The "on download failed" event is about every download, not only catalogue jobs:
    a SABnzbd failure reaches the notification channels, and a job that was
    already failed is not announced again on the next pass."""

    from unittest.mock import AsyncMock

    database = _database(tmp_path)
    item = _prowlarr_item(usenet_release(), info_hash="b" * 40)
    sab = FakeSAB(tmp_path / "download")
    manager = _manager(tmp_path, database, item, sab=sab)
    manager.service.notifier = SimpleNamespace(job_failed=AsyncMock(return_value=True))
    job = database.create_torrent_download("kamui", item)
    database.set_torrent_download_protocol(job["id"], "usenet")
    database.update_torrent_download(job["id"], status="queued", client_id="nzo_1")
    sab.state = {
        "where": "history",
        "status": "Failed",
        "fail_message": "Not on your server(s)",
        "cat": "tankarr",
    }

    await manager.poll_once()
    await manager.poll_once()

    assert database.get_torrent_download(job["id"])["status"] == "failed"
    manager.service.notifier.job_failed.assert_awaited_once()
    title, detail = manager.service.notifier.job_failed.await_args.args
    assert title == database.get_manga("kamui")["title"]
    assert "Not on your server(s)" in detail


def test_the_chapter_ladder_follows_the_same_rule():
    item = {
        "id": "x",
        "title": "Example Work c012 (Digital)",
        "seeders": 5,
        "size_bytes": 20_000_000,
    }

    def pick(download):
        return pick_chapter_release(
            [{**item, "download": download}], title="Example Work", chapter="12"
        )[0]

    assert pick(None)
    assert pick({"status": "failed", "retryable": True})
    assert pick({"status": "failed"}) is None


@pytest.mark.asyncio
async def test_metadata_time_counts_from_the_first_request_to_peers(tmp_path: Path):
    database = _database(tmp_path)
    item = torrent_item()
    qbit = FakeQBitTorrent(tmp_path / "download")
    manager = _manager(tmp_path, database, item, qbit=qbit)
    job = database.create_torrent_download("kamui", item)
    with database.connect() as connection:
        connection.execute(
            "UPDATE torrent_download SET created_at='2026-01-01T00:00:00+00:00'"
        )
    state = {"hash": job["info_hash"], "category": "tankarr", "progress": 0}
    qbit.current = {**state, "state": "queuedDL"}
    await manager.poll_once()
    assert database.get_torrent_download(job["id"]).get("metadata_since") is None

    qbit.current = {**state, "state": "metaDL"}
    await manager.poll_once()
    await manager.poll_once()
    assert database.get_torrent_download(job["id"])["status"] == "queued"
    assert qbit.deleted == []

    database.update_torrent_download(
        job["id"],
        metadata_since=(datetime.now(UTC) - timedelta(minutes=31)).isoformat(),
    )
    await manager.poll_once()
    assert database.get_torrent_download(job["id"])["qbit_state"] == "metadata_timeout"

    qbit.current = {**state, "state": "metaDL"}
    await manager.retry(job["id"])
    await manager.poll_once()
    assert database.get_torrent_download(job["id"])["status"] == "queued"
    assert manager.release_blocklist() == []


@pytest.mark.asyncio
async def test_a_finished_torrent_waits_for_the_disk_and_is_then_imported(
    tmp_path: Path,
):
    database = _database(tmp_path)
    item = torrent_item()
    qbit = FakeQBitTorrent(tmp_path / "download")
    manager = _manager(tmp_path, database, item, qbit=qbit)
    job = database.create_torrent_download("kamui", item)
    qbit.current = {
        "hash": job["info_hash"],
        "category": "tankarr",
        "state": "uploading",
        "progress": 1,
    }
    attempts = []

    class FullDisk:
        async def import_torrent_download(self, *_args, **_kwargs):
            attempts.append(1)
            raise OSError(errno.ENOSPC, "No space left on device")

    manager.importer = FullDisk()
    with pytest.raises(OSError):
        await manager.poll_once()
    assert database.get_torrent_download(job["id"])["status"] == "completed"
    await manager.poll_once()
    assert len(attempts) == 1

    manager.service.clear_local_fault()
    manager.importer = SuccessfulImporter()
    await manager.poll_once()
    assert database.get_torrent_download(job["id"])["status"] == "imported"


@pytest.mark.asyncio
async def test_a_full_additional_folder_holds_up_only_its_own_series(
    tmp_path: Path, monkeypatch
):
    database, service, (job, other) = download_fixture(tmp_path)
    folder = tmp_path / "comics"
    root_id = add_folder(service, folder, label="Comics")
    service.roots.place("manga-1", root_id)
    free = {folder: 10, tmp_path / "library": 10**12}
    monkeypatch.setattr(
        "tankarr.service_downloads.shutil.disk_usage",
        lambda path: SimpleNamespace(free=free.get(Path(path), 10**12)),
    )
    attempts = []

    def full(*_args, **_kwargs):
        attempts.append(1)
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr("tankarr.service_downloads.install_atomically", full)
        await service.process_download_job(job["id"])
        waiting = database.get_job(job["id"])
        assert waiting["status"] == "queued" and waiting["next_retry_at"]
        assert "Library folder Comics is full" in waiting["message"]
        assert service.local_fault() is None
        # The next one is not fetched only to fail as well.
        await service.process_download_job(other["id"])
        assert "Comics is full" in database.get_job(other["id"])["message"]
        assert len(attempts) == 1

    free[folder] = 10**12
    make_due(database, job["id"])
    await service.process_download_job(job["id"])
    assert database.get_job(job["id"])["status"] == "completed"


@pytest.mark.asyncio
async def test_a_full_main_disk_still_pauses_everything_and_is_named(
    tmp_path: Path, monkeypatch
):
    database, service, (job, _) = download_fixture(tmp_path)
    folder = tmp_path / "comics"
    service.roots.place("manga-1", add_folder(service, folder, label="Comics"))
    free = {service.settings.data_dir: 5}
    monkeypatch.setattr(
        "tankarr.service_downloads.shutil.disk_usage",
        lambda path: SimpleNamespace(free=free.get(Path(path), 10)),
    )

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("tankarr.service_downloads.install_atomically", full)
    await service.process_download_job(job["id"])
    fault = service.local_fault()
    assert fault["paused"] and str(service.settings.data_dir) in fault["detail"]


@pytest.mark.asyncio
async def test_a_finished_torrent_for_a_full_folder_does_not_hold_the_others(
    tmp_path: Path,
):
    database = _database(tmp_path)
    item = torrent_item()
    qbit = FakeQBitTorrent(tmp_path / "download")
    manager = _manager(tmp_path, database, item, qbit=qbit)
    job = database.create_torrent_download("kamui", item)
    qbit.current = {
        "hash": job["info_hash"],
        "category": "tankarr",
        "state": "uploading",
        "progress": 1,
    }

    class FullDisk:
        async def import_torrent_download(self, *_args, **_kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

    manager.importer = FullDisk()
    manager.service.blame_full_folder = lambda _exc, _manga: LibraryRootUnavailable(
        "Library folder Comics is full"
    )
    await manager.poll_once()
    stored = database.get_torrent_download(job["id"])
    assert stored["status"] == "completed"
    assert "Library folder Comics is full" in stored["message"]
    assert manager.service.local_fault() is None


@pytest.mark.asyncio
async def test_a_job_planned_for_an_old_library_folder_is_planned_again(
    tmp_path: Path,
):
    """The library folder setting changed while a download was queued: its
    recorded path is outside the library. It used to raise before any error
    handling, stay queued and block the one download slot for good."""

    database, service, (job, _later) = download_fixture(tmp_path)
    old = tmp_path / "old-library" / "Example" / "Example c001.cbz"
    with database.connect() as connection:
        connection.execute(
            "UPDATE download_job SET planned_path=? WHERE id=?", (str(old), job["id"])
        )

    await service.process_download_job(job["id"])

    current = database.get_job(job["id"])
    assert current["status"] == "completed", current["message"]
    assert Path(current["planned_path"]).is_relative_to(service.settings.library_dir)
    assert not old.exists()
