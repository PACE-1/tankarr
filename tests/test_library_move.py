"""Moving a series between library folders never loses a file."""

from __future__ import annotations

import errno
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tankarr import library_move
from tankarr.library_move import STAGING_PREFIX, LibraryMoves
from tankarr.library_roots import LibraryRootError
from tankarr.service import TankarrService
from tests.test_deletion import (
    UnusedProvider,
    add_downloaded_chapter,
    chapter,
    make_service,
    manga,
)
from tests.test_library_roots import add_folder, installation, mount, unmount

__all__ = ["installation"]

BOOKS = {"chapter-1": b"first book", "chapter-2": b"second book", "chapter-3": b"3"}


def shelf(tmp_path: Path):
    """A series with three books and covers, and an empty second folder."""

    database, service, _reader = make_service(tmp_path)
    main, comics = tmp_path / "library", tmp_path / "comics"
    root_id = add_folder(service, comics, label="Comics")
    files: dict[str, Path] = {}
    for number, (chapter_id, content) in enumerate(BOOKS.items(), start=1):
        path, _ = add_downloaded_chapter(
            database, main, manga(), chapter(chapter_id, str(number))
        )
        path.write_bytes(content)
        files[chapter_id] = path
    first = files["chapter-1"]
    first.with_suffix(".jpg").write_bytes(b"book cover")
    (first.parent / "cover.jpg").write_bytes(b"series cover")
    return SimpleNamespace(
        database=database,
        service=service,
        moves=LibraryMoves(service),
        main=main,
        comics=comics,
        root_id=root_id,
        files=files,
    )


def tree(folder: Path) -> dict[str, bytes]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and path.name != ".tankarr-library-id"
    }


def restart(world) -> None:
    world.service = TankarrService(
        world.service.settings, world.database, UnusedProvider(), world.service.komga
    )
    world.moves = LibraryMoves(world.service)


def due_now(world) -> None:
    with world.database.connect() as connection:
        connection.execute("UPDATE library_move SET retry_after=0")


def request(world, target: str | None = None):
    return world.moves.request("manga-1", target or world.root_id)


def assert_in(world, folder: Path, books: dict[str, bytes]) -> None:
    """Every book is recorded in, and stored in, one folder and only there."""

    assert world.service.roots.folder_of_series("manga-1") == folder
    other = world.comics if folder == world.main else world.main
    assert tree(folder) == books
    assert tree(other) == {}
    assert not list(world.main.glob(f"{STAGING_PREFIX}*"))
    assert not list(world.comics.glob(f"{STAGING_PREFIX}*"))
    for chapter_id, content in BOOKS.items():
        row = world.database.get_chapter(chapter_id)
        assert row["downloaded"] is True
        assert Path(row["library_path"]).is_relative_to(folder)
        assert Path(row["library_path"]).read_bytes() == content
        for job in world.database.list_chapter_job_paths(chapter_id):
            assert job["result_path"] == row["library_path"]


@pytest.mark.asyncio
async def test_a_failed_move_of_a_deleted_series_does_not_keep_its_folder(tmp_path):
    world = shelf(tmp_path)
    world.files["chapter-2"].unlink()  # missing on disk: the move stops
    request(world)
    await world.moves.run_pending()
    assert [move["state"] for move in world.moves.listing()] == ["failed"]
    await world.service.delete_manga("manga-1")
    await world.moves.run_pending()
    assert world.moves.listing() == []
    world.service.roots.remove(world.root_id)


@pytest.mark.asyncio
async def test_a_move_takes_books_covers_and_job_history_along(tmp_path: Path):
    world = shelf(tmp_path)
    books = tree(world.main)
    assert len(books) == 5
    request(world)
    await world.moves.run_pending()
    assert_in(world, world.comics, books)
    assert world.moves.listing() == []
    # The emptied series folder is gone.
    assert [path.name for path in world.main.iterdir()] == [".tankarr-library-id"]
    # The moved books behave like any other: organizing finds nothing to do.
    result = await world.service.organize_library()
    assert (result["moved"], result["organization_blocked"]) == (0, False)

    request(world, "default")
    await world.moves.run_pending()
    assert_in(world, world.main, books)
    world.service.roots.remove(world.root_id)


@pytest.mark.asyncio
async def test_a_move_reaches_another_filesystem(tmp_path: Path):
    shared = Path("/dev/shm")
    if not os.access(shared, os.W_OK) or (
        shared.stat().st_dev == tmp_path.stat().st_dev
    ):
        pytest.skip("needs a second filesystem")
    world = shelf(tmp_path)
    books = tree(world.main)
    with tempfile.TemporaryDirectory(dir=shared) as directory:
        world.comics = Path(directory) / "comics"
        world.root_id = add_folder(world.service, world.comics, label="Other disk")
        request(world)
        await world.moves.run_pending()
        assert_in(world, world.comics, books)
        request(world, "default")
        await world.moves.run_pending()
        assert_in(world, world.main, books)


@pytest.mark.asyncio
async def test_a_series_without_files_moves_at_once(tmp_path: Path):
    world = shelf(tmp_path)
    world.database.upsert_manga(manga("empty", "Empty"), "en", "none")
    world.moves.request("empty", world.root_id)
    await world.moves.run_pending()
    assert world.database.get_manga("empty")["library_root_id"] == world.root_id
    assert world.moves.listing() == []


@pytest.mark.asyncio
async def test_unknown_files_and_other_series_stay(tmp_path: Path):
    world = shelf(tmp_path)
    note = world.files["chapter-1"].parent / "notes.txt"
    note.write_text("mine")
    neighbour, _ = add_downloaded_chapter(
        world.database, world.main, manga("other", "Other"), chapter("other-1", "1")
    )
    request(world)
    await world.moves.run_pending()
    assert note.read_text() == "mine"
    assert neighbour.exists()
    assert not world.files["chapter-1"].exists()


@pytest.mark.asyncio
async def test_originals_are_deleted_only_after_a_durable_commit(
    tmp_path: Path, monkeypatch
):
    """A power cut must not undo the commit once the originals are gone."""

    world = shelf(tmp_path)
    modes = []
    real = world.moves._refuse_running_jobs

    def spy(connection, manga_id):
        if connection.in_transaction:
            modes.append(connection.execute("PRAGMA synchronous").fetchone()[0])
            assert all(path.exists() for path in world.files.values())
        real(connection, manga_id)

    monkeypatch.setattr(world.moves, "_refuse_running_jobs", spy)
    request(world)
    await world.moves.run_pending()
    assert modes == [2]  # FULL
    assert_in(world, world.comics, tree(world.comics))
    with world.database.connect() as connection:
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 1


CRASHES = [
    "after some copies",
    "after all copies",
    "before the first final name",
    "between two final names",
    "before the database commit",
    "after the database commit",
    "between two deletions",
]


def crash_at(world, monkeypatch, point: str) -> None:
    """Stop dead at one step: nothing after it runs, no tidying either."""

    class Crash(RuntimeError):
        pass

    moves = world.moves

    async def no_tidying(*_args, **_kwargs):
        return None

    monkeypatch.setattr(moves, "_settle", no_tidying)

    def after(calls: int, function, count=None):
        count = count if count is not None else [0]

        def wrapped(*args, **kwargs):
            if count[0] == calls:
                raise Crash(point)
            count[0] += 1
            return function(*args, **kwargs)

        return wrapped

    if point == "after some copies":
        monkeypatch.setattr(moves, "_copy", after(2, moves._copy))
    elif point == "after all copies":
        monkeypatch.setattr(moves, "_publish", after(0, moves._publish))
    elif point == "before the first final name":
        monkeypatch.setattr(
            library_move,
            "publish_without_overwrite",
            after(0, library_move.publish_without_overwrite),
        )
    elif point == "between two final names":
        monkeypatch.setattr(
            library_move,
            "publish_without_overwrite",
            after(2, library_move.publish_without_overwrite),
        )
    elif point == "before the database commit":
        monkeypatch.setattr(moves, "_commit", after(0, moves._commit))
    elif point == "after the database commit":
        monkeypatch.setattr(moves, "_clean", after(0, moves._clean))
    elif point == "between two deletions":
        # Two checks per file: the original and its copy.
        monkeypatch.setattr(moves, "_proven", after(4, moves._proven))
    else:
        raise AssertionError(point)


@pytest.mark.asyncio
@pytest.mark.parametrize("point", CRASHES)
async def test_a_crash_at_any_step_is_finished_after_a_restart(
    tmp_path: Path, monkeypatch, point: str
):
    world = shelf(tmp_path)
    books = tree(world.main)
    request(world)
    with monkeypatch.context() as patched:
        crash_at(world, patched, point)
        await world.moves.run_pending()
    # Whatever the database says now, every book it names is there.
    for chapter_id, content in BOOKS.items():
        recorded = Path(world.database.get_chapter(chapter_id)["library_path"])
        assert recorded.read_bytes() == content
    (journal,) = world.moves.listing()
    assert journal["state"] in {"copying", "publishing", "cleaning"}

    restart(world)
    await world.moves.run_pending()
    assert_in(world, world.comics, books)
    assert world.moves.listing() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("point", CRASHES)
@pytest.mark.parametrize("away", ["library", "comics"])
async def test_a_folder_missing_after_a_crash_only_delays_the_move(
    tmp_path: Path, monkeypatch, point: str, away: str
):
    world = shelf(tmp_path)
    books = tree(world.main)
    request(world)
    with monkeypatch.context() as patched:
        crash_at(world, patched, point)
        await world.moves.run_pending()
    folder = tmp_path / away
    disk = unmount(folder)
    before = tree(disk), tree(world.main), tree(world.comics)

    restart(world)
    await world.moves.run_pending()
    assert len(world.moves.listing()) == 1
    assert (tree(disk), tree(world.main), tree(world.comics))[0] == before[0]
    assert tree(folder) == {}

    mount(folder, disk)
    restart(world)
    due_now(world)
    await world.moves.run_pending()
    assert_in(world, world.comics, books)


@pytest.mark.asyncio
async def test_a_full_disk_leaves_the_series_where_it_was(tmp_path: Path, monkeypatch):
    world = shelf(tmp_path)
    books = tree(world.main)
    real = world.moves._copy

    def full(move_id, source, stage):
        if len(list(stage.parent.iterdir())) == 2:
            stage.write_bytes(b"half")
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return real(move_id, source, stage)

    monkeypatch.setattr(world.moves, "_copy", full)
    request(world)
    await world.moves.run_pending()
    (journal,) = world.moves.listing()
    assert (journal["state"], "full" in journal["message"]) == ("failed", True)
    assert_in(world, world.main, books)

    # The operator makes room and asks again.
    monkeypatch.setattr(world.moves, "_copy", real)
    request(world)
    await world.moves.run_pending()
    assert_in(world, world.comics, books)


@pytest.mark.asyncio
async def test_too_little_space_is_refused_before_copying(tmp_path: Path):
    world = shelf(tmp_path)
    books = tree(world.main)
    world.service.settings.import_disk_reserve_bytes = 1024**5
    request(world)
    await world.moves.run_pending()
    (journal,) = world.moves.listing()
    assert journal["state"] == "failed"
    assert "Not enough space" in journal["message"]
    assert_in(world, world.main, books)


@pytest.mark.asyncio
@pytest.mark.parametrize("appears", ["before", "during"])
async def test_a_file_in_the_way_is_never_overwritten(
    tmp_path: Path, monkeypatch, appears: str
):
    world = shelf(tmp_path)
    books = tree(world.main)
    in_the_way = world.comics / world.files["chapter-2"].relative_to(world.main)

    def put():
        in_the_way.parent.mkdir(parents=True, exist_ok=True)
        in_the_way.write_bytes(b"somebody else's")

    if appears == "before":
        put()
    else:
        # Between the last check and the final name of this very file.
        real = library_move.publish_without_overwrite

        def publish(source, destination):
            if destination == in_the_way:
                put()
            real(source, destination)

        monkeypatch.setattr(library_move, "publish_without_overwrite", publish)
    request(world)
    await world.moves.run_pending()
    (journal,) = world.moves.listing()
    assert journal["state"] == "failed"
    assert "already there" in journal["message"]
    assert tree(world.main) == books
    assert list(tree(world.comics).values()) == [b"somebody else's"]
    assert world.database.get_manga("manga-1")["library_root_id"] is None


@pytest.mark.asyncio
async def test_a_poster_left_without_its_book_does_not_block_the_move(tmp_path: Path):
    world = shelf(tmp_path)
    books = tree(world.main)
    folder = world.comics / world.files["chapter-1"].parent.relative_to(world.main)
    folder.mkdir(parents=True)
    poster = folder / world.files["chapter-1"].with_suffix(".jpg").name
    poster.write_bytes(b"old poster")
    (folder / "cover.jpg").write_bytes(b"old cover")

    request(world)
    await world.moves.run_pending()

    assert world.moves.listing() == []
    recycled = list(world.comics.glob(".tankarr-delete-*/*.quarantined"))
    assert {path.read_bytes() for path in recycled} == {b"old poster", b"old cover"}
    assert world.service.roots.folder_of_series("manga-1") == world.comics
    assert {name: (world.comics / name).read_bytes() for name in books} == books
    assert tree(world.main) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["poster", "cover"])
async def test_the_poster_of_another_book_stays_in_the_way(tmp_path: Path, name: str):
    world = shelf(tmp_path)
    books = tree(world.main)
    folder = world.comics / world.files["chapter-1"].parent.relative_to(world.main)
    folder.mkdir(parents=True)
    path = folder / (
        "cover.jpg"
        if name == "cover"
        else world.files["chapter-1"].with_suffix(".jpg").name
    )
    path.write_bytes(b"theirs")
    path.with_suffix(".pdf").write_bytes(b"a book Tankarr does not know")

    request(world)
    await world.moves.run_pending()

    (journal,) = world.moves.listing()
    assert journal["state"] == "failed" and "already there" in journal["message"]
    assert path.read_bytes() == b"theirs"
    assert tree(world.main) == books


@pytest.mark.asyncio
async def test_a_target_that_goes_away_during_the_copy_only_delays_the_move(
    tmp_path: Path, monkeypatch
):
    world = shelf(tmp_path)
    books = tree(world.main)
    real, disks = world.moves._copy, []

    def copy(move_id, source, stage):
        if not disks and any(stage.parent.iterdir()):
            disks.append(unmount(world.comics))
        return real(move_id, source, stage)

    monkeypatch.setattr(world.moves, "_copy", copy)
    request(world)
    await world.moves.run_pending()

    (journal,) = world.moves.listing()
    assert journal["state"] == "queued"
    assert "Comics" in journal["message"] and ".part" not in journal["message"]
    assert tree(world.main) == books and tree(world.comics) == {}

    mount(world.comics, disks[0])
    due_now(world)
    await world.moves.run_pending()
    assert_in(world, world.comics, books)


@pytest.mark.asyncio
async def test_copies_of_a_failed_move_are_cleared_when_its_folder_is_back(
    tmp_path: Path, monkeypatch
):
    world = shelf(tmp_path)

    def cannot_clear(_move):
        raise OSError(errno.EIO, "Input/output error")

    with monkeypatch.context() as patched:
        patched.setattr(library_move, "_read_back", lambda _path: "something else")
        patched.setattr(world.moves, "_start", lambda move_id: None)
        patched.setattr(world.moves, "_wipe_staging", cannot_clear)
        request(world)
        await world.moves.run_pending()
    (journal,) = world.moves.listing()
    assert journal["state"] == "failed"
    assert list(world.comics.glob(f"{STAGING_PREFIX}*"))

    await world.moves.run_pending()
    assert not list(world.comics.glob(f"{STAGING_PREFIX}*"))
    assert [move["state"] for move in world.moves.listing()] == ["failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["book", "folder", "target"])
async def test_a_symbolic_link_stops_the_move(tmp_path: Path, where: str):
    world = shelf(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    book = world.files["chapter-2"]
    if where == "book":
        book.rename(outside / "book.cbz")
        book.symlink_to(outside / "book.cbz")
    elif where == "folder":
        book.parent.rename(outside / "series")
        book.parent.symlink_to(outside / "series")
    else:
        (world.comics / book.parent.name).symlink_to(outside)
    request(world)
    await world.moves.run_pending()
    (journal,) = world.moves.listing()
    assert journal["state"] == "failed", journal
    assert world.database.get_manga("manga-1")["library_root_id"] is None
    for path, content in zip(world.files.values(), BOOKS.values(), strict=True):
        assert path.read_bytes() == content
    if where == "target":
        assert list(outside.iterdir()) == []


@pytest.mark.asyncio
async def test_a_copy_that_differs_is_not_trusted(tmp_path: Path, monkeypatch):
    world = shelf(tmp_path)
    books = tree(world.main)
    monkeypatch.setattr(library_move, "_read_back", lambda _path: "0" * 64)
    request(world)
    await world.moves.run_pending()
    (journal,) = world.moves.listing()
    assert "differs from the original" in journal["message"]
    assert_in(world, world.main, books)


@pytest.mark.asyncio
async def test_a_damaged_copy_keeps_the_original_after_a_crash(
    tmp_path: Path, monkeypatch
):
    world = shelf(tmp_path)
    request(world)
    with monkeypatch.context() as patched:
        crash_at(world, patched, "after the database commit")
        await world.moves.run_pending()
    copy = Path(world.database.get_chapter("chapter-2")["library_path"])
    copy.write_bytes(b"SECOND BOOK")  # same size, other bytes
    restart(world)
    await world.moves.run_pending()
    assert world.files["chapter-2"].read_bytes() == BOOKS["chapter-2"]
    assert not world.files["chapter-1"].exists()


@pytest.mark.asyncio
async def test_books_that_change_during_the_copy_are_copied_again(
    tmp_path: Path, monkeypatch
):
    world = shelf(tmp_path)
    real, changed = world.moves._copy_files, []

    def copy_files(*args):
        real(*args)
        if not changed:
            changed.append(True)
            world.files["chapter-1"].write_bytes(b"a better first book")
            new, _ = add_downloaded_chapter(
                world.database, world.main, manga(), chapter("chapter-4", "4")
            )
            new.write_bytes(b"new arrival")

    monkeypatch.setattr(world.moves, "_copy_files", copy_files)
    request(world)
    await world.moves.run_pending()
    assert tree(world.main) == {}
    moved = tree(world.comics)
    assert len(moved) == 6
    assert {b"a better first book", b"new arrival"} <= set(moved.values())


@pytest.mark.asyncio
async def test_a_running_download_is_waited_for(tmp_path: Path):
    world = shelf(tmp_path)
    books = tree(world.main)
    world.database.upsert_chapters("manga-1", [chapter("chapter-9", "9")])
    job = world.database.create_job("manga-1", "chapter-9", "en")["id"]
    world.database.update_job(job, status="downloading")
    request(world)
    await world.moves.run_pending()
    (journal,) = world.moves.listing()
    assert journal["state"] == "queued"
    assert "running download" in journal["message"]
    assert_in(world, world.main, books)
    world.database.update_job(job, status="failed")
    due_now(world)
    await world.moves.run_pending()
    assert_in(world, world.comics, books)


@pytest.mark.asyncio
async def test_a_series_deleted_during_the_copy_ends_the_move(
    tmp_path: Path, monkeypatch
):
    world = shelf(tmp_path)
    real = world.moves._copy_files

    def copy_files(*args):
        real(*args)
        world.database.delete_manga_record("manga-1")

    monkeypatch.setattr(world.moves, "_copy_files", copy_files)
    books = tree(world.main)
    request(world)
    await world.moves.run_pending()
    assert world.moves.listing() == []
    assert tree(world.main) == books  # deleted without its files
    assert tree(world.comics) == {}


@pytest.mark.asyncio
async def test_a_move_can_be_cancelled_until_it_is_published(
    tmp_path: Path, monkeypatch
):
    world = shelf(tmp_path)
    books = tree(world.main)
    move_id = request(world)["id"]
    real = world.moves._copy

    def copy(*args):
        world.moves.cancel(move_id)
        return real(*args)

    monkeypatch.setattr(world.moves, "_copy", copy)
    await world.moves.run_pending()
    assert world.moves.listing() == []
    assert_in(world, world.main, books)

    monkeypatch.setattr(world.moves, "_copy", real)
    move_id = request(world)["id"]
    with monkeypatch.context() as patched:
        crash_at(world, patched, "after the database commit")
        await world.moves.run_pending()
    with pytest.raises(LibraryRootError, match="being put in place"):
        world.moves.cancel(move_id)


@pytest.mark.asyncio
async def test_a_folder_in_use_by_a_move_cannot_be_removed(tmp_path: Path):
    world = shelf(tmp_path)
    request(world)
    with pytest.raises(LibraryRootError, match="still being moved"):
        world.service.roots.remove(world.root_id)
    with pytest.raises(LibraryRootError, match="already being moved"):
        request(world)


def test_a_folder_that_is_away_is_refused_at_once(tmp_path: Path):
    world = shelf(tmp_path)
    unmount(world.comics)
    with pytest.raises(RuntimeError, match="marker|tankarr-library-id"):
        request(world)
    assert world.moves.listing() == []


@pytest.mark.asyncio
async def test_copies_nobody_knows_are_cleared(tmp_path: Path):
    world = shelf(tmp_path)
    orphan = world.comics / f"{STAGING_PREFIX}{'a' * 32}"
    orphan.mkdir()
    (orphan / "x.part").write_bytes(b"copy")
    keep = world.comics / f"{STAGING_PREFIX}notes"
    keep.mkdir()
    await world.moves.run_pending()
    assert not orphan.exists()
    assert keep.exists()


def test_a_series_is_moved_over_the_api(installation):  # noqa: F811
    client: TestClient = installation.client
    service = installation.app.state.service
    database = installation.app.state.database
    root_id = add_folder(service, installation.path / "comics")
    path, _ = add_downloaded_chapter(
        database, installation.path / "library", manga(), chapter("chapter-1", "1")
    )
    url = "/api/manga/manga-1/move"
    assert client.post(url, json={"library_root": "default"}).status_code == 409
    assert client.post(url, json={"library_root": "0" * 16}).status_code == 409
    assert (
        client.post(
            "/api/manga/nothing/move", json={"library_root": root_id}
        ).status_code
        == 404
    )
    queued = client.post(url, json={"library_root": root_id})
    assert queued.status_code == 202, queued.text
    for _ in range(400):
        if not client.get("/api/library/moves").json()["moves"]:
            break
        time.sleep(0.02)
    assert client.get("/api/manga/manga-1").json()["library_root_id"] == root_id
    assert not path.exists()
    assert client.delete("/api/library/moves/nothing").status_code == 404


@pytest.mark.asyncio
async def test_an_import_that_starts_while_files_are_published_only_delays_the_move(
    tmp_path: Path, monkeypatch
):
    world = shelf(tmp_path)
    world.database.upsert_chapters("manga-1", [chapter("chapter-9", "9")])
    job = world.database.create_job("manga-1", "chapter-9", "en")["id"]
    publish, settle = library_move.publish_without_overwrite, world.moves._settle
    replaced = world.files["chapter-1"]

    def start_import(*args):
        world.database.update_job(job, status="downloading")
        return publish(*args)

    async def import_first(*args):
        # The import takes the library lock before the move is settled.
        if world.database.get_job(job)["status"] == "downloading":
            replaced.write_bytes(b"a better first book")
            world.database.update_job(job, status="failed")
        await settle(*args)

    monkeypatch.setattr(library_move, "publish_without_overwrite", start_import)
    monkeypatch.setattr(world.moves, "_settle", import_first)
    request(world)
    await world.moves.run_pending()
    (journal,) = world.moves.listing()
    assert journal["state"] == "queued"
    assert tree(world.comics) == {}

    monkeypatch.setattr(library_move, "publish_without_overwrite", publish)
    monkeypatch.setitem(BOOKS, "chapter-1", b"a better first book")
    books = tree(world.main)
    due_now(world)
    await world.moves.run_pending()
    assert_in(world, world.comics, books)
