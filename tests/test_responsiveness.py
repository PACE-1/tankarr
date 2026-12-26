"""Long library work must not freeze the interface, the reader or the health check."""

from __future__ import annotations

import asyncio
import threading
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from tankarr import native_reader
from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.importer import LibraryImporter
from tankarr.monitor import ReleaseMonitor
from tankarr.worker import DownloadWorker
from tests.test_app_e2e import provision_library_identity
from tests.test_deletion import add_downloaded_chapter, chapter, make_service, manga
from tests.test_native_reader import image_bytes, seed_reader


class Gate:
    """Holds one library operation inside its worker thread until opened."""

    def __init__(self, monkeypatch, target, name):
        self.loop = asyncio.get_running_loop()
        self.loop_thread = threading.get_ident()
        self.entered = asyncio.Event()
        self.opened = threading.Event()
        original = getattr(target, name)

        def held(*args, **kwargs):
            assert threading.get_ident() != self.loop_thread, "ran on the event loop"
            self.loop.call_soon_threadsafe(self.entered.set)
            assert self.opened.wait(30)
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, held)

    async def reached_by(self, task):
        waiting = asyncio.create_task(self.entered.wait())
        await asyncio.wait({task, waiting}, return_when=asyncio.FIRST_COMPLETED)
        if not self.entered.is_set():
            waiting.cancel()
            await task
            pytest.fail("the operation finished without reaching the gate")


@pytest.mark.asyncio
async def test_health_and_reader_answer_during_a_library_scan(tmp_path, monkeypatch):
    app, database = seed_reader(tmp_path)
    service = app.state.service
    gate = Gate(monkeypatch, service, "_organize_library_files")
    scan = asyncio.create_task(service.organize_library())
    try:
        await gate.reached_by(scan)
        assert service._mutation_lock.locked()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # The bound only turns a hang into a failure.
            async with asyncio.timeout(20):
                health = await client.get("/api/health")
                system = await client.get("/api/system/health")
                book = await client.get("/api/reader/books/book-1")
                page = await client.get("/api/reader/books/book-1/pages/0")
                bookmark = await client.put(
                    "/api/reader/series/series-1/bookmark",
                    json={"release_id": "book-1", "page_index": 1},
                )
        assert not scan.done() and service._mutation_lock.locked()
    finally:
        gate.opened.set()
        await asyncio.gather(scan, return_exceptions=True)
    assert [r.status_code for r in (health, system, book, page, bookmark)] == [200] * 5
    assert page.content == image_bytes((800, 1200), "red")
    assert database.reader_bookmark("series-1", user_id=1)["page_index"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "call"),
    [
        ("_organize_library_files", lambda s, _p: s.rename_manga("manga-1", "New")),
        (
            "_organize_library_files",
            lambda s, _p: s.apply_metadata_title("manga-1", "New"),
        ),
        ("_stage_library_files", lambda s, _p: s.delete_volume_files("manga-1", "1")),
        (
            "_stage_library_files",
            lambda s, _p: s.delete_chapter_files("manga-1", ["c"]),
        ),
        (
            "_stage_library_files",
            lambda s, p: s.delete_manga(
                "manga-1", delete_files=True, confirmation_snapshot=p
            ),
        ),
        ("_library_root", lambda s, _p: s.delete_empty_library_folders(["Empty"])),
        ("_library_root", lambda s, _p: s.recover_file_quarantines()),
        ("_library_root", lambda s, _p: s.purge_recycle_bin()),
        (
            "_publish_metadata_to_library_locked",
            lambda s, _p: s.publish_metadata_to_library("manga-1"),
        ),
    ],
    ids=[
        "rename",
        "metadata-title",
        "delete-volume",
        "delete-chapters",
        "delete-series",
        "empty-folders",
        "recovery",
        "recycle-bin",
        "publish-metadata",
    ],
)
async def test_file_work_leaves_the_loop_and_keeps_the_lock_when_cancelled(
    tmp_path, monkeypatch, step, call
):
    database, service, _komga = make_service(tmp_path)
    add_downloaded_chapter(
        database, tmp_path / "library", manga(), chapter("c", "1", volume="1")
    )
    service.last_deletion_recovery = None
    snapshot = (await service.preview_manga_deletion("manga-1"))["snapshot"]
    gate = Gate(monkeypatch, service, step)
    task = asyncio.create_task(call(service, snapshot))
    try:
        await gate.reached_by(task)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        # Its thread still moves files: the lock stays taken.
        assert not task.done() and service._mutation_lock.locked()
        gate.opened.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        gate.opened.set()
        await asyncio.gather(task, return_exceptions=True)
    assert not service._mutation_lock.locked()


@pytest.mark.asyncio
async def test_a_torrent_archive_is_scanned_off_the_event_loop(tmp_path, monkeypatch):
    database, service, _komga = make_service(tmp_path)
    importer = LibraryImporter(service.settings, database, service)
    loop_thread = threading.get_ident()
    seen = []

    def scan(*_args, **_kwargs):
        seen.append(threading.get_ident())
        raise RuntimeError("scanned")

    monkeypatch.setattr(importer, "scan_torrent_content", scan)
    with pytest.raises(RuntimeError, match="scanned"):
        await importer.import_torrent_download({"title": "Example"}, tmp_path)
    assert seen and seen[0] != loop_thread


# Remote calls before the lock ------------------------------------------------


class UnlockedProvider:
    """A source that fails the test when it is asked under the library lock."""

    def __init__(self):
        self.service = None
        self.during = lambda: None
        self.languages = []

    async def get_manga(self, _manga_id):
        assert not self.service._mutation_lock.locked()
        return manga()

    async def list_chapters(self, _manga_id, language):
        assert not self.service._mutation_lock.locked()
        self.languages.append(language)
        during, self.during = self.during, lambda: None
        during()
        return [chapter(f"c-{language}", "1", language=language)]


def remote_service(tmp_path):
    database, service, _komga = make_service(tmp_path)
    provider = UnlockedProvider()
    provider.service = service
    service.providers = {"mangadex": provider}
    service.provider_for = lambda _name=None: provider
    return database, service, provider


@pytest.mark.asyncio
async def test_sources_are_asked_before_the_library_is_locked(tmp_path):
    database, service, _provider = remote_service(tmp_path)
    await service.add_manga("manga-1", "en", "none")
    assert (await service.refresh_manga("manga-1"))["seen"] == 1
    assert (await service.refresh_metadata("manga-1"))["id"] == "manga-1"
    database.upsert_release_source(
        "manga-1",
        provider="mangadex",
        provider_manga_id="work",
        title="Example",
        source_url=None,
        source_name=None,
        language="en",
        match_confidence=1,
        match_reason="fixture",
    )
    removed = await service.remove_release_source("manga-1", "mangadex", "work")
    assert removed["releases_forgotten"] == 1


@pytest.mark.asyncio
async def test_a_refresh_follows_a_language_chosen_while_the_source_answered(tmp_path):
    database, service, provider = remote_service(tmp_path)
    database.upsert_manga(manga(), "en", "none")
    provider.during = lambda: database.update_manga(
        "manga-1", {"preferred_language": "fr"}
    )
    result = await service.refresh_manga("manga-1", "en")
    assert provider.languages == ["en", "fr"]
    assert result["language"] == "fr"
    assert database.get_manga("manga-1")["preferred_language"] == "fr"
    assert [c["id"] for c in database.list_all_chapters("manga-1")] == ["c-fr"]


@pytest.mark.asyncio
async def test_a_source_unmapped_while_it_answered_is_not_unmapped_twice(tmp_path):
    database, service, provider = remote_service(tmp_path)
    database.upsert_manga(manga(), "en", "none")
    database.upsert_release_source(
        "manga-1",
        provider="mangadex",
        provider_manga_id="work",
        title="Example",
        source_url=None,
        source_name=None,
        language="en",
        match_confidence=1,
        match_reason="fixture",
    )
    provider.during = lambda: database.delete_release_source(
        "manga-1", "mangadex", "work"
    )
    with pytest.raises(KeyError):
        await service.remove_release_source("manga-1", "mangadex", "work")


@pytest.mark.asyncio
async def test_the_reader_server_is_prepared_before_the_library_is_locked(tmp_path):
    _database, service, komga = make_service(tmp_path)
    komga.configured = True

    async def prepare():
        assert not service._mutation_lock.locked()
        return {"ready": True}

    komga.prepare_for_moves = AsyncMock(side_effect=prepare)
    result = await service.organize_library()
    assert result["komga_prepare"] == {"ready": True}
    with pytest.raises(ValueError, match="already applied"):
        await service.rename_library(snapshot="fixture")
    assert komga.prepare_for_moves.await_count == 2


# Reading while files move ----------------------------------------------------


def rewrite_book(path: Path, color: str) -> bytes:
    page = image_bytes((800, 1200), color)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("page-1.jpg", page)
        archive.writestr("page-2.jpg", page)
    return page


@pytest.mark.parametrize("stage", ["before-listing", "after-listing"])
def test_reader_never_serves_the_book_that_took_the_old_path(
    tmp_path, monkeypatch, stage
):
    app, database = seed_reader(tmp_path)
    first, second = (
        Path(database.get_chapter(f"book-{n}")["library_path"]) for n in (1, 2)
    )
    expected, other = rewrite_book(first, "green"), rewrite_book(second, "yellow")
    moved = first.with_name("moved.cbz")
    page_names = native_reader._page_names
    calls = []

    def renumber():
        # A renumbering: book 1 leaves its path and book 2 takes it.
        first.rename(moved)
        database.mark_chapter_downloaded("book-1", moved)
        second.rename(first)
        database.mark_chapter_downloaded("book-2", first)

    def interleaved(path):
        calls.append(path)
        if len(calls) == 1 and stage == "before-listing":
            renumber()
        names = page_names(path)
        if len(calls) == 1 and stage == "after-listing":
            renumber()
        return names

    monkeypatch.setattr(native_reader, "_page_names", interleaved)
    client = TestClient(app)
    assert client.get("/api/reader/books/book-1/pages/0").content == expected
    assert client.get("/api/reader/books/book-2/pages/0").content == other
    assert calls == [first, moved, first]


def test_reader_reports_a_missing_book_at_once(tmp_path, monkeypatch):
    app, database = seed_reader(tmp_path)
    Path(database.get_chapter("book-1")["library_path"]).unlink()

    def never(_seconds):
        raise AssertionError("nothing is moving, so there is nothing to wait for")

    monkeypatch.setattr(native_reader.time, "sleep", never)
    client = TestClient(app)
    assert client.get("/api/reader/books/book-1/pages/0").status_code == 404
    assert client.get("/api/reader/books/book-1").status_code == 404


def test_a_book_retired_while_saving_does_not_take_the_bookmark_back(
    tmp_path, monkeypatch
):
    app, database = seed_reader(tmp_path)
    save = database.save_reader_bookmark

    def retired_first(*args, **kwargs):
        # The check and the save share one write transaction.
        assert getattr(database._read_snapshot, "connection", None) is not None
        return save(*args, **kwargs)

    monkeypatch.setattr(database, "save_reader_bookmark", retired_first)
    response = TestClient(app).put(
        "/api/reader/series/series-1/bookmark",
        json={"release_id": "book-1", "page_index": 1},
    )
    assert response.status_code == 200


# Shutdown --------------------------------------------------------------------


def test_shutdown_finishes_after_a_background_task_failed(tmp_path, monkeypatch):
    failed = threading.Event()
    stopped = []

    async def broken_indexer(*_args, **_kwargs):
        failed.set()
        raise RuntimeError("fixture task failure")

    async def broken_stop(_self):
        stopped.append("monitor")
        raise RuntimeError("fixture stop failure")

    async def worker_stop(_self):
        stopped.append("worker")

    monkeypatch.setattr("tankarr.app.run_indexer", broken_indexer)
    monkeypatch.setattr(ReleaseMonitor, "stop", broken_stop)
    monkeypatch.setattr(DownloadWorker, "stop", worker_stop)
    monkeypatch.setattr(DownloadWorker, "start", AsyncMock())
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        metadata_enabled=False,
        suwayomi_enabled=False,
    )
    provision_library_identity(settings)
    app = create_app(settings)
    close = app.state.database.close

    def closed():
        stopped.append("database")
        close()

    monkeypatch.setattr(app.state.database, "close", closed)
    with TestClient(app) as client:
        assert failed.wait(20)
        assert client.get("/api/health").status_code == 200
    assert stopped == ["monitor", "worker", "database"]
    assert app.state.api_executor._shutdown
