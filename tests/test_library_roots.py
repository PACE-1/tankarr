"""Additional library folders: placing, routing, and folders that go away."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.archive import package_cbz
from tankarr.config import Settings
from tankarr.database import SCHEMA_VERSION, Database
from tankarr.failures import (
    LOCAL,
    LibraryRootUnavailable,
    LibraryUnavailable,
    failure_scope,
    pauses_downloads,
)
from tankarr.library_roots import (
    MARKER,
    LibraryRootError,
    LibraryRoots,
    reader_key,
    split_reader_key,
)
from tankarr.naming import final_library_path
from tankarr.readonly_libraries import ReadOnlyLibraries, ReadOnlyLibraryError
from tankarr.rooted_reader import RootedReader
from tankarr.service import TankarrService
from tests.test_deletion import (
    ReconcilingKomga,
    UnusedProvider,
    add_downloaded_chapter,
    chapter,
    make_reconciling_service,
    make_service,
    manga,
    provision_library_identity,
)

MAIN_BOOK = ("manga-1", "Example")
COMIC_BOOK = ("comic-1", "Harbor Tales")


def add_folder(service: TankarrService, path: Path, **options) -> str:
    path.mkdir(parents=True, exist_ok=True)
    return service.roots.add(str(path), **options)["id"]


def two_folders(tmp_path: Path):
    """One series in the main library and one in a second folder."""

    database, service, reader = make_service(tmp_path)
    comics = tmp_path / "comics"
    root_id = add_folder(service, comics, label="Comics", categories=["comic"])
    main_file, _ = add_downloaded_chapter(
        database, tmp_path / "library", manga(*MAIN_BOOK), chapter("chapter-1", "1")
    )
    comic = manga(*COMIC_BOOK)
    database.upsert_manga(comic, "en", "none")
    service.roots.place(comic["id"], root_id)
    comic_file, _ = add_downloaded_chapter(
        database, comics, comic, chapter("chapter-2", "1")
    )
    return SimpleNamespace(
        database=database,
        service=service,
        reader=reader,
        root_id=root_id,
        comics=comics,
        main_file=main_file,
        comic_file=comic_file,
    )


def unmount(folder: Path) -> Path:
    """What a missing mount looks like: the bare, empty mount point."""

    away = folder.with_name(f"{folder.name}-away")
    folder.rename(away)
    folder.mkdir()
    return away


def mount(folder: Path, away: Path) -> None:
    folder.rmdir()
    away.rename(folder)


def rows(database: Database) -> list[tuple]:
    """Everything recorded about the series in the second folder."""

    with database.connect() as connection:
        return [
            tuple(row)
            for table in ("manga", "chapter_release", "download_job")
            for row in connection.execute(f"SELECT * FROM {table} ORDER BY id")
            if COMIC_BOOK[0] in tuple(row)
        ]


# ---------------------------------------------------------------- one folder


def test_an_upgrade_leaves_every_series_in_the_main_library(tmp_path: Path):
    """From the schema of 1.x installations and from the version before."""

    for version in (16, SCHEMA_VERSION - 1):
        path = tmp_path / f"schema-{version}.sqlite3"
        database = Database(path)
        database.initialize()
        database.upsert_manga(manga(), "en", "all")
        database.upsert_chapters("manga-1", [chapter("chapter-1", "1")])
        database.mark_chapter_downloaded("chapter-1", tmp_path / "library/a.cbz")
        database.close()
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            before = connection.execute(
                "SELECT id, title, monitor_mode FROM manga"
            ).fetchall()
            connection.execute("ALTER TABLE manga DROP COLUMN library_root_id")
            connection.execute("DROP TABLE library_root")
            connection.execute(f"PRAGMA user_version={version}")
        connection.close()

        database = Database(path)
        database.initialize()
        with database.connect() as connection:
            assert (
                connection.execute("PRAGMA user_version").fetchone()[0]
                == SCHEMA_VERSION
            )
            after = connection.execute(
                "SELECT id, title, monitor_mode FROM manga"
            ).fetchall()
        assert [tuple(row) for row in after] == before
        assert database.get_manga("manga-1")["library_root_id"] is None
        assert database.get_chapter("chapter-1")["library_path"] == str(
            tmp_path / "library/a.cbz"
        )
        roots = LibraryRoots(Settings(library_dir=tmp_path / "library"), database)
        assert roots.additional() == []
        assert roots.folder_of_series("manga-1") == tmp_path / "library"
        database.close()


@pytest.mark.asyncio
async def test_one_folder_uses_the_reader_client_itself(tmp_path: Path):
    _database, service, reader = make_service(tmp_path)
    assert service.reader is reader
    assert service._library_roots() == [tmp_path / "library"]
    assert "folders_away" not in service.library_status()


# ------------------------------------------------------------ adding a folder


def test_a_folder_must_not_overlap_anything_tankarr_uses(tmp_path: Path):
    database, service, _ = make_service(tmp_path)
    settings = service.settings
    for name in ("import", "torrents", "usenet"):
        (tmp_path / name).mkdir()
    settings.import_dir = tmp_path / "import"
    settings.torrent_download_dir = tmp_path / "torrents"
    settings.usenet_download_dir = tmp_path / "usenet"
    add_folder(service, tmp_path / "comics")
    refused = [
        tmp_path,  # holds the library, the data and everything else
        settings.library_dir,
        settings.library_dir / "Series",
        settings.library_dir / ".tankarr-delete-0" / "Series",
        settings.data_dir,
        settings.data_dir / "deeper",
        settings.import_dir,
        settings.torrent_download_dir / "deeper",
        settings.usenet_download_dir,
        tmp_path / "comics",
        tmp_path / "comics" / "Series",
        Path("/"),
    ]
    for path in refused:
        path.mkdir(parents=True, exist_ok=True)
        with pytest.raises(LibraryRootError):
            service.roots.add(str(path))
        if path not in (settings.library_dir, settings.data_dir, tmp_path / "comics"):
            assert not (path / MARKER).exists()
    assert len(service.roots.additional()) == 1


def test_a_folder_that_is_not_a_plain_writable_folder_is_refused(tmp_path: Path):
    _database, service, _ = make_service(tmp_path)
    (tmp_path / "comics").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "comics")
    (tmp_path / "file").write_text("x")
    for path in ("", "comics", str(tmp_path / "link"), str(tmp_path / "file")):
        with pytest.raises(LibraryRootError):
            service.roots.add(path)
    with pytest.raises(LibraryRootError):
        service.roots.add(str(tmp_path / "missing"))
    assert service.roots.additional() == []


def test_a_copy_of_a_configured_library_is_refused(tmp_path: Path):
    _database, service, _ = make_service(tmp_path)
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / MARKER).write_text((tmp_path / "library" / MARKER).read_text())
    with pytest.raises(LibraryRootError, match="marker"):
        service.roots.add(str(copy))


def test_read_only_libraries_and_folders_exclude_each_other(tmp_path: Path):
    database, service, _ = make_service(tmp_path)
    add_folder(service, tmp_path / "comics")
    libraries = ReadOnlyLibraries(service.settings, database, service)
    with pytest.raises(ReadOnlyLibraryError):
        libraries.add_root(str(tmp_path / "comics"))
    (tmp_path / "shelf").mkdir()
    libraries.add_root(str(tmp_path / "shelf"))
    with pytest.raises(LibraryRootError, match="read-only"):
        service.roots.add(str(tmp_path / "shelf"))


def test_a_folder_that_holds_series_cannot_be_removed(tmp_path: Path):
    world = two_folders(tmp_path)
    with pytest.raises(LibraryRootError, match="still holds 1 series"):
        world.service.roots.remove(world.root_id)
    assert world.service.roots.get(world.root_id)
    # Not even by going around the check.
    with (
        pytest.raises(sqlite3.IntegrityError),
        world.database.connect() as connection,
    ):
        connection.execute("DELETE FROM library_root")


@pytest.mark.asyncio
async def test_a_folder_with_an_unfinished_deletion_cannot_be_removed(tmp_path: Path):
    world = two_folders(tmp_path)
    await world.service.enqueue_manga_deletion(COMIC_BOOK[0], delete_files=True)
    with pytest.raises(LibraryRootError, match="finishing deletions"):
        world.service.roots.remove(world.root_id)
    assert world.comic_file.exists()
    await world.service.process_series_deletions()
    assert not world.comic_file.exists()
    world.service.roots.remove(world.root_id)
    assert world.main_file.exists()


# ------------------------------------------------------------------- routing


@pytest.mark.asyncio
async def test_new_series_go_to_the_folder_of_their_kind(tmp_path: Path):
    database, service, _ = make_service(tmp_path)
    comics = add_folder(service, tmp_path / "comics", categories=["comic"])

    async def added(source_id: int, choice=None, **record) -> str | None:
        saved = await service.add_catalogue_series(
            {
                "external_id": str(source_id),
                "title": f"Work {source_id}",
                "authors": [],
                "status": "completed",
                **record,
            },
            "en",
            "none",
            library_root=choice,
        )
        return database.get_manga(saved["id"])["library_root_id"]

    assert await added(1, content_kind="comic") == comics
    assert await added(2, content_kind="manga", original_language="ja") is None
    assert await added(3, "default", content_kind="comic") is None
    assert await added(4, comics, content_kind="manga") == comics
    with pytest.raises(LibraryRootError):
        await added(5, "0" * 16, content_kind="comic")
    assert len(database.list_manga()) == 4


def test_one_kind_of_series_goes_to_one_folder(tmp_path: Path):
    _database, service, _ = make_service(tmp_path)
    first = add_folder(service, tmp_path / "one", categories=["comic", "manhwa"])
    with pytest.raises(LibraryRootError, match="already go to"):
        add_folder(service, tmp_path / "two", categories=["comic"])
    with pytest.raises(LibraryRootError, match="Unknown kind"):
        add_folder(service, tmp_path / "two", categories=["unknown"])
    service.roots.update(first, categories=["comic"], label="Comics")
    assert service.roots.route("manhwa") is None
    assert service.roots.get(first).label == "Comics"


def test_a_series_with_files_is_never_placed_elsewhere(tmp_path: Path):
    world = two_folders(tmp_path)
    world.service.roots.place(MAIN_BOOK[0], world.root_id)
    assert world.database.get_manga(MAIN_BOOK[0])["library_root_id"] is None


# --------------------------------------------------------- everyday operation


@pytest.mark.asyncio
async def test_each_folder_has_its_own_recycle_bin(tmp_path: Path):
    world = two_folders(tmp_path)
    await world.service.delete_chapter_files(COMIC_BOOK[0], ["chapter-2"], recycle=True)
    assert not world.comic_file.exists()
    (kept,) = world.comics.glob(".tankarr-delete-*/*.quarantined")
    assert kept.read_bytes() == b"cbz"
    assert not list((tmp_path / "library").glob(".tankarr-delete-*"))
    assert world.main_file.exists()

    purged = await world.service.purge_recycle_bin(
        now=datetime.now(UTC) + timedelta(days=4000)
    )
    assert not kept.exists(), purged
    assert world.main_file.exists()


@pytest.mark.asyncio
async def test_an_interrupted_deletion_is_undone_in_its_own_folder(tmp_path: Path):
    world = two_folders(tmp_path)
    world.service._stage_library_files([world.comic_file])
    assert not world.comic_file.exists()
    restarted = TankarrService(
        world.service.settings, world.database, UnusedProvider(), world.reader
    )
    result = await restarted.recover_file_quarantines()
    assert result["rolled_back"] == 1
    assert result["recovery_blocked"] is False
    assert world.comic_file.read_bytes() == b"cbz"


@pytest.mark.asyncio
async def test_organizing_renames_inside_the_folder_of_the_series(tmp_path: Path):
    world = two_folders(tmp_path)
    misplaced = world.comics / "Old name" / "book.cbz"
    misplaced.parent.mkdir()
    world.comic_file.rename(misplaced)
    world.comic_file.parent.rmdir()
    world.database.mark_chapter_downloaded("chapter-2", misplaced)

    result = await world.service.organize_library()

    assert result["organization_blocked"] is False, result
    assert world.comic_file.exists()
    assert not misplaced.parent.exists()
    assert world.main_file.exists()
    assert world.database.get_chapter("chapter-2")["library_path"] == str(
        world.comic_file
    )


@pytest.mark.asyncio
async def test_untracked_files_are_found_and_recycled_per_folder(tmp_path: Path):
    world = two_folders(tmp_path)
    stray = world.comics / "Stray" / "stray.cbz"
    stray.parent.mkdir()
    stray.write_bytes(b"stray")
    found = world.service.library_orphans()
    assert [entry["folder"] for entry in found["folders"]] == [str(stray.parent)]
    reviewed = {entry["folder"]: entry["snapshot"] for entry in found["folders"]}
    outcome = await world.service.recycle_library_orphans(reviewed)
    assert outcome["recycled"] == 1
    assert not stray.exists()
    assert list(world.comics.glob(".tankarr-delete-*/*.quarantined"))
    assert world.comic_file.exists() and world.main_file.exists()


@pytest.mark.asyncio
async def test_empty_folders_are_removed_only_inside_the_folders(tmp_path: Path):
    world = two_folders(tmp_path)
    (world.comics / "Empty").mkdir()
    (tmp_path / "library" / "Empty").mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    preview = world.service.library_folder_cleanup()
    assert set(preview["empty_folders"]) == {"Empty", str(world.comics / "Empty")}
    with pytest.raises(ValueError):
        await world.service.delete_empty_library_folders([str(outside)])
    with pytest.raises(ValueError):
        await world.service.delete_empty_library_folders([str(world.comics)])
    await world.service.delete_empty_library_folders(preview["empty_folders"])
    assert not (world.comics / "Empty").exists()
    assert not (tmp_path / "library" / "Empty").exists()
    assert outside.exists()


# ----------------------------------------------------- a folder that went away


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unmounted", "missing", "another disk"])
async def test_an_absent_folder_never_looks_like_deleted_files(
    tmp_path: Path, state: str
):
    world = two_folders(tmp_path)
    service, database = world.service, world.database
    away = unmount(world.comics)
    if state == "missing":
        world.comics.rmdir()
    elif state == "another disk":
        (world.comics / MARKER).write_text("f" * 32 + "\n")
    before = rows(database)
    organized = await service.organize_library()
    assert organized["series_out_of_reach"] == 1
    assert organized["organization_blocked"] is False
    assert database.get_setting("library_organization_stamp") is None
    service.audit_library_page_quality()
    service.library_orphans()
    service.library_folder_cleanup()
    await service.automatic_library_cleanup(datetime.now(UTC))
    await service.purge_recycle_bin()
    recovery = await service.recover_file_quarantines()
    assert recovery["recovery_blocked"] is False
    # The reader is told about the main library's books, and only those.
    assert service._tracked_library_relative_paths() == (
        world.main_file.relative_to(tmp_path / "library").as_posix(),
    )
    with pytest.raises(LibraryRootUnavailable):
        await service.delete_chapter_file(COMIC_BOOK[0], "chapter-2")

    assert rows(database) == before
    assert service.library_status()["folders_away"]
    assert service.library_status()["available"] is True

    if state != "missing":
        for item in world.comics.iterdir():
            item.unlink()
    else:
        world.comics.mkdir()
    mount(world.comics, away)
    assert await service.recover_returned_folders() is True
    assert (await service.organize_library())["series_out_of_reach"] == 0
    assert world.comic_file.exists()
    assert database.get_chapter("chapter-2")["downloaded"] is True


@pytest.mark.asyncio
async def test_a_deletion_waits_for_its_folder(tmp_path: Path):
    world = two_folders(tmp_path)
    await world.service.enqueue_manga_deletion(COMIC_BOOK[0], delete_files=True)
    away = unmount(world.comics)
    await world.service.process_series_deletions()
    (pending,) = world.database.pending_series_deletions()
    assert "LibraryRootUnavailable" in pending["last_error"]
    mount(world.comics, away)
    assert world.comic_file.exists()
    with world.database.connect() as connection:
        connection.execute("UPDATE series_deletion_request SET retry_after=0")
    await world.service.process_series_deletions()
    assert world.database.pending_series_deletions() == []
    assert not world.comic_file.exists()


@pytest.mark.asyncio
async def test_an_interrupted_deletion_waits_for_its_folder(tmp_path: Path):
    """Its series stay closed until the folder is back and was checked."""

    world = two_folders(tmp_path)
    world.service._stage_library_files([world.comic_file])
    away = unmount(world.comics)
    restarted = TankarrService(
        world.service.settings, world.database, UnusedProvider(), world.reader
    )
    result = await restarted.recover_file_quarantines()
    assert result["recovery_blocked"] is False
    assert len(world.database.list_deletion_operations()) == 1
    assert await restarted.recover_returned_folders() is False

    mount(world.comics, away)
    with pytest.raises(LibraryRootUnavailable, match="checked first"):
        await restarted.delete_chapter_file(COMIC_BOOK[0], "chapter-2")
    assert await restarted.recover_returned_folders() is True
    assert world.comic_file.read_bytes() == b"cbz"
    assert world.database.list_deletion_operations() == []
    assert await restarted.recover_returned_folders() is False


@pytest.mark.asyncio
async def test_a_series_never_falls_back_to_the_main_library(tmp_path: Path):
    """A row naming an unknown folder must not resolve to other files."""

    world = two_folders(tmp_path)
    connection = sqlite3.connect(world.database.path)
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("DELETE FROM library_root")
    connection.commit()
    connection.close()
    with pytest.raises(LibraryRootUnavailable):
        world.service._series_root(COMIC_BOOK[0])


def test_an_absent_folder_does_not_pause_the_other_downloads():
    error = LibraryRootUnavailable("Library folder Comics has no marker")
    assert failure_scope(error) == LOCAL
    assert pauses_downloads(error) is False
    assert pauses_downloads(LibraryUnavailable("gone")) is True


class PageProvider:
    """Serves one chapter; the test decides what happens during the download."""

    name = "mangadex"
    label = "Pages"
    search_mode = "manual"

    def __init__(self, during=lambda: None):
        self.during = during
        self.calls = 0

    async def download_pages(self, _chapter_id, directory, progress, **_options):
        self.calls += 1
        self.during()
        Path(directory).mkdir(parents=True, exist_ok=True)
        from PIL import Image

        paths = []
        for number in range(1, 3):
            path = Path(directory) / f"{number:03d}.png"
            Image.effect_noise((800, 1200), 60).save(path)
            paths.append(path)
        await progress(2, 2)
        return paths


def download_world(tmp_path: Path, during=lambda: None):
    world = two_folders(tmp_path)
    provider = PageProvider(during)
    world.service.providers["mangadex"] = provider
    world.database.upsert_chapters(
        COMIC_BOOK[0], [chapter("chapter-3", "2", volume=None)]
    )
    world.job = world.database.create_job(COMIC_BOOK[0], "chapter-3", "en")["id"]
    world.provider = provider
    return world


@pytest.mark.asyncio
async def test_a_download_lands_in_the_folder_of_its_series(tmp_path: Path):
    world = download_world(tmp_path)
    await world.service.process_download_job(world.job)
    job = world.database.get_job(world.job)
    assert job["status"] == "completed", job["message"]
    stored = Path(world.database.get_chapter("chapter-3")["library_path"])
    assert stored.is_file()
    assert stored.is_relative_to(world.comics)
    assert not list((tmp_path / "library").rglob("*Harbor*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "during"])
async def test_a_download_waits_for_an_absent_folder(tmp_path: Path, when: str):
    away: list[Path] = []
    world = download_world(
        tmp_path,
        (lambda: None)
        if when == "before"
        else (lambda: away.append(unmount(tmp_path / "comics"))),
    )
    if when == "before":
        away.append(unmount(world.comics))
    await world.service.process_download_job(world.job)
    job = world.database.get_job(world.job)
    assert job["status"] == "queued", job
    assert job["next_retry_at"] > datetime.now(UTC).timestamp() + 60
    assert "library folder" in job["message"]
    assert world.database.get_chapter("chapter-3")["downloaded"] is False
    # Nothing was written into the empty mount point.
    assert list(world.comics.iterdir()) == []

    mount(world.comics, away[0])
    world.provider.during = lambda: None
    assert job["retry_count"] == 0
    world.database.update_job(world.job, next_retry_at=0)
    await world.service.process_download_job(world.job)
    assert world.database.get_job(world.job)["status"] == "completed"
    assert world.comic_file.exists()


# -------------------------------------------------------------------- readers


def test_reader_keys_keep_the_same_name_in_two_folders_apart():
    root = SimpleNamespace(id="0123456789abcdef")
    assert reader_key(None, "Series/a.cbz") == "Series/a.cbz"
    key = reader_key(root, "Series/a.cbz")
    assert key != "Series/a.cbz"
    assert split_reader_key(key) == (root.id, "Series/a.cbz")
    assert split_reader_key("Series/a.cbz") == (None, "Series/a.cbz")


class FakeReader:
    """Remembers what each library of the reader was asked."""

    configured = True
    asked: list[tuple[str, str, list[str]]] = []

    def __init__(self, settings):
        self.library = settings.komga_library_id

    async def scan(self, paths=()):
        self.asked.append((str(self.library), "scan", list(paths)))
        return {"configured": True, "triggered": True, "tracked": len(list(paths))}

    async def catalogue_for_paths(self, paths):
        return {
            "configured": True,
            "books": {path: {"series_id": self.library} for path in paths},
            "series": {self.library: {}},
        }


@pytest.mark.asyncio
async def test_each_mapped_folder_is_its_own_reader_library(tmp_path: Path):
    world = two_folders(tmp_path)
    world.service.settings.komga_library_id = "main"
    FakeReader.asked = []
    reader = RootedReader(FakeReader(world.service.settings), world.service.roots)
    keys = world.service._tracked_library_relative_paths()
    assert len(keys) == 2

    # Not mapped: the reader hears nothing about it.
    await reader.scan(keys)
    assert [item[0] for item in FakeReader.asked] == ["main"]

    world.service.roots.update(world.root_id, reader_library="comics-library")
    FakeReader.asked = []
    report = await reader.scan(keys)
    assert [(item[0], len(item[2])) for item in FakeReader.asked] == [
        ("main", 1),
        ("comics-library", 1),
    ]
    assert report["tracked"] == 2
    catalogue = await reader.catalogue_for_paths(keys)
    assert set(catalogue["books"]) == set(keys)

    # Not mounted: again nothing, above all not "these books are gone".
    unmount(world.comics)
    FakeReader.asked = []
    await reader.scan(keys)
    assert [item[0] for item in FakeReader.asked] == ["main"]
    assert not hasattr(reader, "purge_stale_trash")


@pytest.mark.asyncio
async def test_a_deletion_receipt_goes_to_the_reader_library_of_its_folder(
    tmp_path: Path,
):
    class Reader(ReconcilingKomga):
        seen: list[tuple[str, list[str]]] = []

        def __init__(self, settings=None):
            super().__init__()
            self.library = getattr(settings, "komga_library_id", "main")

        async def reconcile_deleted(self, paths, *, safety_check):
            self.seen.append((self.library, list(paths)))
            return await super().reconcile_deleted(paths, safety_check=safety_check)

    Reader.seen = []
    database, service = make_reconciling_service(tmp_path, Reader())
    root_id = add_folder(service, tmp_path / "comics", reader_library="comics-library")
    database.upsert_manga(manga(*COMIC_BOOK), "en", "none")
    service.roots.place(COMIC_BOOK[0], root_id)
    stored, _ = add_downloaded_chapter(
        database, tmp_path / "comics", manga(*COMIC_BOOK), chapter("chapter-2", "1")
    )
    await service.delete_chapter_file(COMIC_BOOK[0], "chapter-2")
    assert Reader.seen == [
        ("comics-library", [stored.relative_to(tmp_path / "comics").as_posix()])
    ]
    assert database.list_deletion_operations() == []


# ------------------------------------------------------------------------ API


@pytest.fixture
def installation(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        frontend_dir=tmp_path / "missing",
        metadata_enabled=False,
        monitor_enabled=False,
        suwayomi_enabled=False,
        update_check_enabled=False,
    )
    provision_library_identity(settings)
    app = create_app(settings)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, app=app, path=tmp_path)


def test_folders_are_managed_over_the_api(installation):
    client, path = installation.client, installation.path
    listed = client.get("/api/library/roots").json()["roots"]
    assert [item["id"] for item in listed] == ["default"]
    (path / "comics").mkdir()
    created = client.post(
        "/api/library/roots",
        json={"path": str(path / "comics"), "categories": ["comic"]},
    )
    assert created.status_code == 201, created.text
    root_id = created.json()["id"]
    assert created.json()["available"] is True
    assert created.json()["free_bytes"] > 0
    assert (
        client.post(
            "/api/library/roots", json={"path": str(path / "library")}
        ).status_code
        == 409
    )
    changed = client.put(
        f"/api/library/roots/{root_id}", json={"reader_library": "/books/comics"}
    ).json()
    assert changed["reader_library"] == "/books/comics"
    assert changed["categories"] == ["comic"]

    manual = client.post(
        "/api/manga/manual",
        json={
            "title": "Harbor Tales",
            "original_language": "it",
            "expected_book_count": 2,
            "library_root": root_id,
        },
    )
    assert manual.status_code == 201, manual.text
    assert manual.json()["library_root_id"] == root_id
    assert "library_root" not in manual.json()["manual_metadata"]
    refused = client.delete(f"/api/library/roots/{root_id}")
    assert refused.status_code == 409
    assert "still holds" in refused.json()["detail"]
    unmount(path / "comics")
    alerts = client.get("/api/system/status").json()
    assert any(
        "Comics" in str(item) or "comics" in str(item)
        for item in alerts.get("alerts", alerts)
    )
    assert client.put("/api/library/roots/nothing", json={}).status_code == 404


def test_the_built_in_reader_opens_books_of_every_folder(installation):
    service = installation.app.state.service
    database = installation.app.state.database
    comics = installation.path / "comics"
    root_id = add_folder(service, comics)
    comic, item = manga(*COMIC_BOOK), chapter("chapter-2", "1")
    database.upsert_manga(comic, "en", "none")
    service.roots.place(comic["id"], root_id)
    database.upsert_chapters(comic["id"], [item])
    from PIL import Image

    page = installation.path / "001.png"
    Image.new("RGB", (80, 120), "white").save(page)
    output = final_library_path(comics, comic, item)
    package_cbz(output, [page], comic, item)
    database.mark_chapter_downloaded("chapter-2", output)
    opened = installation.client.get("/api/reader/books/chapter-2")
    assert opened.status_code == 200, opened.text
    assert opened.json()["page_count"] == 1
    # A path outside every folder stays refused.
    outside = installation.path / "outside.cbz"
    os.link(output, outside)
    database.mark_chapter_downloaded("chapter-2", outside)
    assert (
        installation.client.get("/api/reader/books/chapter-2/pages/0").status_code
        == 403
    )


def test_preflight_reports_an_extra_folder_whose_disk_is_not_mounted(tmp_path):
    from tankarr.library_roots import MARKER
    from tankarr.operations import local_preflight

    database, service, _reader = make_service(tmp_path)
    comics = tmp_path / "comics"
    root_id = add_folder(service, comics, label="Comics")
    checks = {c["id"]: c for c in local_preflight(service.settings, service)["checks"]}
    assert checks[f"library_{root_id}"]["status"] == "ok"
    # The disk is gone: an empty folder is left at the mount point.
    (comics / MARKER).unlink()
    checks = {c["id"]: c for c in local_preflight(service.settings, service)["checks"]}
    assert checks[f"library_{root_id}"]["status"] == "error"
    assert "not be mounted" in checks[f"library_{root_id}"]["detail"]


@pytest.mark.asyncio
async def test_an_unused_main_library_needs_no_reader_library(tmp_path: Path):
    _database, service, _ = make_service(tmp_path)
    service.settings.komga_library_id = "deleted-from-the-reader"
    folder = add_folder(
        service,
        tmp_path / "comics",
        categories=["comic", "novel"],
        reader_library="comics-library",
    )
    assert not service.roots.main_unused()
    assert service.roots.route("manga") is None
    mangas = add_folder(
        service,
        tmp_path / "manga",
        categories=["manga", "manhwa", "manhua"],
        reader_library="manga-library",
    )
    assert service.roots.main_unused()
    assert service.roots.route("unknown") == mangas
    assert service.roots.route("comic") == folder

    FakeReader.asked = []
    reader = RootedReader(FakeReader(service.settings), service.roots)
    await reader.scan([])
    assert sorted(item[0] for item in FakeReader.asked) == [
        "comics-library",
        "manga-library",
    ]
    catalogue = await reader.catalogue_for_paths([])
    assert catalogue["configured"] is True

    # A series in the main library brings its reader library back.
    _database.upsert_manga(manga(*MAIN_BOOK), "en", "none")
    assert not service.roots.main_unused()
    assert service.roots.route("unknown") is None
    FakeReader.asked = []
    await reader.scan([])
    assert "deleted-from-the-reader" in [item[0] for item in FakeReader.asked]
