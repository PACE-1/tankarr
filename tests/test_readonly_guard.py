"""The operator's own files, visible under a second, writable path.

A library folder and a read-only library can be two mounts of one storage. The
tests give the storage two paths: ``storage/manga`` is the library folder, and
``collections/manga`` the read-only library. Only the storage says that both
hold the same files.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tankarr.archive import package_cbz, sha256
from tankarr.database import ADOPTED_PROVIDER, AdoptedFileProtected
from tankarr.library_move import LibraryMoves
from tankarr.library_roots import LibraryRootError
from tankarr.metadata.publications import publication_metadata_key
from tankarr.metadata.service import MetadataService
from tankarr.naming import final_library_path
from tankarr.readonly_libraries import ReadOnlyLibraries, ReadOnlyLibraryError
from tests.test_assembled_upgrade import archive
from tests.test_deletion import (
    add_downloaded_chapter,
    chapter,
    make_service,
    manga,
)
from tests.test_importer import PNG
from tests.test_library_roots import installation

__all__ = ["installation"]

SERIES = "Example (Unknown Author)"


def adopt(database, root_id: str, view: Path, relative: str, series: str) -> None:
    """Record one book of a read-only library, as an adoption does."""

    info = (view / relative).stat()
    folder = (view / relative).is_dir()
    book = f"adopted-{relative}"
    database.upsert_chapters(series, [chapter(book, None, volume="90")])
    with database.connect() as connection:
        connection.execute(
            "UPDATE chapter_release SET provider=?, downloaded=1 WHERE id=?",
            (ADOPTED_PROVIDER, book),
        )
        connection.execute(
            "INSERT INTO adopted_file VALUES (?,?,?,'volume',?,?,?,?,'now','now')",
            (
                book,
                root_id,
                relative,
                "folder" if folder else "zip",
                0 if folder else info.st_size,
                info.st_mtime_ns,
                info.st_ino,
            ),
        )


def add_readonly_root(database, root_id: str, path: Path) -> None:
    # Not through the API: it stores the resolved path, and a symbolic link
    # stands in for the second mount here.
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO readonly_library_root VALUES (?,?,?,'now')",
            (root_id, str(path), root_id),
        )


@pytest.fixture
def world(tmp_path: Path):
    database, service, reader = make_service(tmp_path)
    folder = tmp_path / "storage" / "manga"
    owned = {
        "Owned/Owned v01.cbz": b"adopted book",
        "Owned/Extras.cbz": b"never adopted",
        "Owned/cover.jpg": b"their cover",
        "Pages/Vol 01/001.jpg": b"page",
        f"{SERIES}/cover.jpg": b"their series cover",
        f"{SERIES}/Example - v001 c009 [en].jpg": b"their poster",
    }
    for name, content in owned.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(content)
    (folder / "Empty").mkdir()
    collections = tmp_path / "collections"
    collections.symlink_to(tmp_path / "storage")
    view = collections / "manga"
    database.upsert_manga(manga(), "en", "none")
    add_readonly_root(database, "ro", view)
    adopt(database, "ro", view, "Owned/Owned v01.cbz", "manga-1")
    adopt(database, "ro", view, "Pages/Vol 01", "manga-1")
    root_id = service.roots.add(str(folder), label="Manga", share_readonly=True)["id"]
    service._library_roots()  # one look at both, as every start takes

    def absent(kind: str) -> None:
        collections.unlink()
        if kind == "empty mount point":
            view.mkdir(parents=True)

    def intact() -> bool:
        return all(
            (folder / name).is_file() and (folder / name).read_bytes() == content
            for name, content in owned.items()
        )

    return SimpleNamespace(
        database=database,
        service=service,
        reader=reader,
        moves=LibraryMoves(service),
        main=tmp_path / "library",
        folder=folder,
        view=view,
        root_id=root_id,
        absent=absent,
        intact=intact,
    )


def place_here(world) -> None:
    world.service.roots.place("manga-1", world.root_id)


def own_book(world, number: str = "1", folder: Path | None = None) -> Path:
    path, _ = add_downloaded_chapter(
        world.database,
        folder or world.folder,
        manga(),
        chapter(f"chapter-{number}", number),
    )
    return path


def claim_adopted_book(world) -> Path:
    """A record that names the operator's book as Tankarr's own file."""

    place_here(world)
    path = world.folder / "Owned/Owned v01.cbz"
    world.database.upsert_chapters("manga-1", [chapter("chapter-1", "1")])
    world.database.mark_chapter_downloaded("chapter-1", path)
    return path


ABSENT = [None, "missing", "empty mount point"]


@pytest.mark.asyncio
@pytest.mark.parametrize("absent", ABSENT)
async def test_owned_files_are_never_untracked(world, absent):
    if absent:
        world.absent(absent)
    listed = world.service.library_orphans()
    assert (listed["available"], listed["count"]) == (True, 0)
    assert world.service.library_folder_cleanup()["empty_count"] == 0
    now = datetime.now(UTC)
    for day in (0, 8, 16):
        counts = await world.service.automatic_library_cleanup(now + timedelta(day))
        assert counts["archives_recycled"] == counts["folders_removed"] == 0
    # The last step does not trust the list it is given either.
    files = {
        path: world.service._archive_identity(path)
        for path in world.folder.rglob("*.cbz")
    }
    world.service._remove_untracked_cbz_files(files, set(), disposition="delete")
    empty = str(world.folder / "Empty")
    removed = await world.service.delete_empty_library_folders([empty])
    assert removed == {"removed": [], "skipped": [empty]}
    assert world.intact()


@pytest.mark.asyncio
async def test_a_disjoint_library_is_cleaned_only_while_all_can_be_compared(world):
    stray = world.main / "Stray/Stray.cbz"
    stray.parent.mkdir()
    stray.write_bytes(b"left over")
    assert world.service.library_orphans()["count"] == 1
    # A second mount of the operator's book, inside the main library.
    os.link(world.folder / "Owned/Owned v01.cbz", stray.with_name("Same.cbz"))
    assert world.service.library_orphans()["count"] == 1
    world.absent("missing")
    assert world.service.library_orphans()["count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("absent", ABSENT)
async def test_a_wrong_record_cannot_delete_or_change_an_adopted_book(world, absent):
    path = claim_adopted_book(world)
    service = world.service
    if absent:
        world.absent(absent)
    with pytest.raises(AdoptedFileProtected):
        await service.delete_chapter_file("manga-1", "chapter-1")
    result = await service.delete_chapter_files("manga-1", ["chapter-1"], recycle=True)
    assert result["deleted"] == 0
    with pytest.raises(AdoptedFileProtected):
        service._retire_duplicate_download({"id": "chapter-1"}, path)
    with pytest.raises(AdoptedFileProtected):
        service._assert_superseded_file_unchanged("chapter-1")
    published = await service.publish_metadata_to_library("manga-1")
    assert "read-only library" in published["errors"][0]["error"]
    with pytest.raises(AdoptedFileProtected):
        service._organize_imported_chapter_locked("chapter-1", sha256(path))
    organized = await service.organize_library()
    assert (organized["moved"], organized["organization_blocked"]) == (0, False)
    await service.rename_manga("manga-1", "Another name")
    assert world.intact()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("absent", ABSENT)
async def test_deleting_a_series_leaves_owned_files(world, absent, queued):
    claim_adopted_book(world)
    own = own_book(world, "2")
    poster = own.with_suffix(".jpg")
    poster.write_bytes(b"by Tankarr")
    world.service.readonly_guard.record([poster])
    if absent:
        world.absent(absent)
    if queued:
        await world.service.enqueue_manga_deletion("manga-1", delete_files=True)
        await world.service.process_series_deletions()
        assert not list(world.database.pending_series_deletions())
    else:
        preview = await world.service.preview_manga_deletion("manga-1")
        assert preview["files"] == 2  # the book and the poster Tankarr wrote
        await world.service.delete_manga(
            "manga-1", delete_files=True, confirmation_snapshot=preview["snapshot"]
        )
    assert not own.exists() and not poster.exists()
    assert world.intact()


@pytest.mark.asyncio
@pytest.mark.parametrize("absent", ABSENT)
async def test_artwork_is_only_replaced_where_tankarr_wrote_it(world, absent):
    place_here(world)
    page = world.main.parent / "001.png"
    page.write_bytes(PNG)
    book = own_book(world)
    book.unlink()
    package_cbz(book, [page], manga(), chapter("chapter-1", "1"))
    data = world.service.settings.data_dir
    art = data / "art.jpg"
    art.write_bytes(b"new art")
    record = {"artwork_path": "art.jpg", "data": {}}
    world.database.get_series_metadata = lambda _id: record
    if absent:
        world.absent(absent)
    alternate = world.folder / SERIES / "cover.png"
    alternate.write_bytes(b"their other cover")
    result = await world.service.publish_metadata_to_library("manga-1")
    assert (result["errors"], result["covers_unchanged"]) == ([], 1)
    assert world.intact() and alternate.read_bytes() == b"their other cover"

    # Without a cover of the operator, Tankarr writes and later renews its own.
    cover = book.parent / "cover.jpg"
    cover.unlink()
    await world.service.publish_metadata_to_library("manga-1")
    art.write_bytes(b"newer art")
    result = await world.service.publish_metadata_to_library("manga-1")
    assert result["series_covers_written"] == 1
    assert cover.read_bytes() == b"newer art"
    assert alternate.exists()


@pytest.mark.asyncio
async def test_a_book_poster_of_the_operator_is_not_replaced(world, tmp_path):
    place_here(world)
    book = own_book(world, "9")
    book.unlink()
    page = tmp_path / "001.png"
    page.write_bytes(PNG)
    package_cbz(book, [page], manga(), chapter("chapter-9", "9"))
    art = world.service.settings.data_dir / "art.jpg"
    art.write_bytes(b"new art")
    key = publication_metadata_key(world.database.get_chapter("chapter-9"), {})
    world.database.list_volume_metadata = lambda _id: [
        {"volume_key": key, "artwork_path": "art.jpg", "data": {}}
    ]
    result = await world.service.publish_metadata_to_library("manga-1")
    assert (result["errors"], result["covers_unchanged"]) == ([], 1)
    assert world.intact()
    book.with_suffix(".jpg").unlink()
    result = await world.service.publish_metadata_to_library("manga-1")
    assert result["book_covers_written"] == 1


def test_a_selected_volume_poster_leaves_owned_ones(world):
    metadata = MetadataService.__new__(MetadataService)
    metadata.database = world.database
    source = world.main.parent / "poster.jpg"
    source.write_bytes(b"selected")
    archive = world.folder / SERIES / "Example - v001 c009 [en].cbz"
    metadata._replace_volume_sidecar(archive, source)
    metadata._replace_volume_sidecar(archive, None)
    assert world.intact()
    other = archive.with_name("Example - v001 c010 [en].cbz")
    theirs = other.with_suffix(".png")
    theirs.write_bytes(b"theirs")
    metadata._replace_volume_sidecar(other, source)
    source.write_bytes(b"selected again")
    metadata._replace_volume_sidecar(other, source)
    assert other.with_suffix(".jpg").read_bytes() == b"selected again"
    metadata._replace_volume_sidecar(other, None)
    assert not other.with_suffix(".jpg").exists()
    assert theirs.read_bytes() == b"theirs"


@pytest.mark.asyncio
async def test_a_move_accepts_an_identical_cover(world):
    book = own_book(world, folder=world.main)
    cover = book.parent / "cover.jpg"
    cover.write_bytes(b"their series cover")
    present = world.folder / SERIES / "cover.jpg"
    before = present.stat()
    world.moves.request("manga-1", world.root_id)
    await world.moves.run_pending()
    assert world.moves.listing() == []
    assert (world.folder / SERIES / book.name).read_bytes() == b"cbz"
    assert not book.exists() and not cover.exists()
    after = present.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert world.intact()


@pytest.mark.asyncio
async def test_an_undone_move_keeps_the_cover_that_was_there(world, monkeypatch):
    book = own_book(world, folder=world.main)
    (book.parent / "cover.jpg").write_bytes(b"their series cover")

    def fail(*_args):
        raise OSError("no commit")

    monkeypatch.setattr(world.moves, "_commit", fail)
    world.moves.request("manga-1", world.root_id)
    await world.moves.run_pending()
    assert [move["state"] for move in world.moves.listing()] == ["failed"]
    assert book.exists() and not (world.folder / SERIES / book.name).exists()
    assert world.intact()


@pytest.mark.asyncio
async def test_an_interrupted_move_does_not_take_back_an_adopted_book(world):
    """The place was taken by the same book while the move was interrupted."""

    book = own_book(world, folder=world.main)
    book.write_bytes(b"adopted book")
    queued = world.moves.request("manga-1", world.root_id)
    item = world.moves._entry(book, world.main)
    item.relative, item.sha256 = "Owned/Owned v01.cbz", sha256(book)
    world.moves._save(
        queued["id"], state="publishing", files_json=json.dumps([asdict(item)])
    )
    world.moves._undo(queued["id"])
    assert world.intact()


@pytest.mark.asyncio
async def test_a_move_does_not_recycle_a_different_owned_cover(world):
    book = own_book(world, folder=world.main)
    (book.parent / "cover.jpg").write_bytes(b"another cover")
    world.moves.request("manga-1", world.root_id)
    await world.moves.run_pending()
    [move] = world.moves.listing()
    assert move["state"] == "failed" and "already there" in move["message"]
    assert book.exists() and world.intact()


@pytest.mark.asyncio
@pytest.mark.parametrize("absent", ABSENT)
async def test_a_move_away_copies_owned_files_and_leaves_them(world, absent):
    claim_adopted_book(world)
    own = own_book(world, "2")
    if absent:
        world.absent(absent)
    world.moves.request("manga-1", "default")
    await world.moves.run_pending()
    assert world.moves.listing() == []
    assert not own.exists()
    assert (world.main / SERIES / "cover.jpg").read_bytes() == b"their series cover"
    assert world.intact()


@pytest.mark.asyncio
async def test_renaming_leaves_owned_artwork_in_place(world):
    place_here(world)
    book = own_book(world)
    await world.service.rename_manga("manga-1", "Another name")
    assert not book.exists()
    assert world.intact()


@pytest.mark.asyncio
async def test_a_file_that_was_there_first_is_not_claimed(world, tmp_path):
    place_here(world)
    theirs = world.folder / SERIES / "Example - v001 c001 [en].cbz"
    theirs.write_bytes(b"cbz")
    staged = tmp_path / "staged.cbz"
    staged.write_bytes(b"cbz")
    world.database.upsert_chapters("manga-1", [chapter("chapter-1", "1")])
    before = world.service._archive_identity(theirs)
    with pytest.raises(AdoptedFileProtected):
        world.service._publish_download_import_locked(
            "chapter-1", staged, theirs, sha256(staged)
        )
    with pytest.raises(AdoptedFileProtected):
        world.service._recover_download_import_locked(
            1, "chapter-1", theirs, sha256(staged), {}
        )
    assert world.database.get_chapter("chapter-1")["downloaded"] is False
    assert world.service._archive_identity(theirs) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["prowlarr", "local"])
async def test_an_import_does_not_claim_an_identical_owned_book(
    world, tmp_path, provider
):
    series = {**manga(), "provider": provider}
    if provider == "local":
        with world.database.connect() as connection:
            connection.execute("UPDATE manga SET provider='local'")
    place_here(world)
    book = {
        **chapter("import", "", volume="1"),
        "chapter": None,
        "provider": provider,
        "release_unit": "volume",
        "pages": 1,
    }
    staged, digest, content = archive(tmp_path, book, "pages")
    theirs = final_library_path(world.folder, series, book)
    theirs.write_bytes(staged.read_bytes())
    before = world.service._archive_identity(theirs)
    with pytest.raises(AdoptedFileProtected):
        if provider == "local":
            world.service._publish_local_import_locked(
                series, book, staged, digest, content, None
            )
        else:
            world.service._publish_external_import_locked(
                "manga-1", book, staged, digest, content
            )
    assert world.service._archive_identity(theirs) == before
    # The same import works once the place is free, also a second time.
    theirs.unlink()
    for _ in range(2):
        if provider == "local":
            world.service._publish_local_import_locked(
                series, book, staged, digest, content, None
            )
        else:
            world.service._publish_external_import_locked(
                "manga-1", book, staged, digest, content
            )
    assert sha256(theirs) == digest


def test_an_edition_does_not_replace_an_adopted_book(world, tmp_path):
    path = claim_adopted_book(world)
    with world.database.connect() as connection:
        connection.execute(
            "UPDATE chapter_release SET library_sha256=? WHERE id='chapter-1'",
            (sha256(path),),
        )
    old = world.database.get_chapter("chapter-1")
    staged, digest, content = archive(tmp_path, old, "better")
    with pytest.raises(AdoptedFileProtected):
        world.service._replace_assembled_import_locked(
            manga(), old, dict(old), staged, digest, content
        )
    assert world.intact()
    # Nothing was written for a replacement that cannot take place.
    assert not list(world.folder.rglob("tankarr-replacement-*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("absent", ABSENT)
async def test_the_recycle_bin_keeps_owned_files_of_an_older_version(world, absent):
    """An older version retired them; only their storage tells whose they are."""

    place_here(world)
    own = own_book(world)
    await world.service.delete_chapter_files("manga-1", ["chapter-1"], recycle=True)
    [ours] = world.folder.glob(".tankarr-delete-*")
    operation = "a" * 32
    theirs = world.folder / f".tankarr-delete-{operation}"
    theirs.mkdir()
    (world.folder / "Owned/cover.jpg").rename(theirs / "000000.quarantined")
    manifest = json.loads((ours / "manifest.json").read_text())
    manifest.pop("checked", None)
    manifest["operation_id"] = operation
    manifest["files"] = [
        {"original": "Owned/cover.jpg", "staged": "000000.quarantined"}
    ]
    (theirs / "manifest.json").write_text(json.dumps(manifest))
    if absent:
        world.absent(absent)
    result = await world.service.purge_recycle_bin(
        now=datetime.now(UTC) + timedelta(days=400)
    )
    assert result == {"files_deleted": 1, "purged": 1, "errors": []}
    assert not own.exists() and not ours.exists()
    assert (theirs / "000000.quarantined").read_bytes() == b"their cover"


@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [False, True])
async def test_the_recycle_bin_never_deletes_an_adopted_book(world, checked):
    operation = "b" * 32
    bin_entry = world.main / f".tankarr-delete-{operation}"
    bin_entry.mkdir()
    staged = bin_entry / "000000.quarantined"
    os.link(world.folder / "Owned/Owned v01.cbz", staged)
    (bin_entry / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "operation_id": operation,
                "state": "committed",
                "missing": 0,
                "disposition": "retain",
                "retired_at": "2020-01-01T00:00:00+00:00",
                "checked": checked,
                "files": [{"original": "A/a.cbz", "staged": staged.name}],
            }
        )
    )
    result = await world.service.purge_recycle_bin()
    assert result == {"files_deleted": 0, "purged": 0, "errors": []}
    quarantine, _state = world.service._load_quarantine_manifest(bin_entry, world.main)
    cleanup = world.service._commit_file_quarantine(quarantine, purge_retained=True)
    assert cleanup["files_deleted"] == 0 and cleanup["cleanup_errors"]
    assert staged.exists()


def test_a_whole_read_only_library_is_never_removed_as_an_empty_folder(world):
    inner = world.folder / "Series" / "Book"
    inner.mkdir(parents=True)
    add_readonly_root(world.database, "inner", world.view / "Series")
    assert world.service._remove_empty_directories({inner}, world.folder) == 1
    assert (world.folder / "Series").is_dir()


@pytest.mark.parametrize("remounted", [False, True])
def test_a_subfolder_mounted_on_its_own_is_recognised(tmp_path, monkeypatch, remounted):
    """No parent of the library folder is the read-only library here."""

    from tankarr import readonly_guard

    database, service, _reader = make_service(tmp_path)
    folder, view = tmp_path / "one series", tmp_path / "collection"
    stray = folder / "Extras.cbz"
    for path in (folder, view):
        path.mkdir()
    stray.write_bytes(b"theirs")
    (view / "Other.cbz").write_bytes(b"x")
    mounts = tmp_path / "mountinfo"
    escaped = str(folder).replace(" ", "\\040")
    mounts.write_text(
        "1 0 0:1 / / rw - overlay overlay rw\n"
        f"2 1 0:37 /manga/One {escaped} rw shared:1 - zfs pool rw\n"
        f"3 1 0:37 /manga {view} ro - zfs pool rw\n"
    )
    monkeypatch.setattr(readonly_guard, "MOUNTINFO", mounts)
    add_readonly_root(database, "ro", view)
    with pytest.raises(LibraryRootError, match="read-only library"):
        service.roots.add(str(folder))
    service.roots.add(str(folder), share_readonly=True)
    if remounted:
        # Gone, and the file system got another device number.
        (view / "Other.cbz").unlink()
        view.rmdir()
        mounts.write_text(
            "1 0 0:1 / / rw - overlay overlay rw\n"
            f"2 1 0:52 /manga/One {escaped} rw - zfs pool rw\n"
        )
    assert service.library_orphans()["count"] == 0
    assert readonly_guard.ReadOnlyGuard(database).protection().owned(stray)
    other = service.settings.library_dir / "cover.jpg"
    other.write_bytes(b"x")
    assert not readonly_guard.ReadOnlyGuard(database).protection().owned(other)


@pytest.fixture
def mounted(tmp_path, monkeypatch):
    """A library folder and a read-only library as two mounts, with own inodes.

    Two real folders stand in for two views of one storage: nothing the file
    system says connects them, as with a server that gives no stable inodes.
    """

    from tankarr import readonly_guard

    database, service, _reader = make_service(tmp_path)
    folder, view = tmp_path / "share", tmp_path / "collection"
    files = ("One/One v01.cbz", "One/Extras.cbz", "One/cover.jpg", "Pages/Vol 1/1.jpg")
    for root in (folder, view):
        for name in files:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(b"theirs")
            os.utime(root / name, ns=(1_700_000_000 * 10**9,) * 2)
    add_readonly_root(database, "ro", view)
    adopt(database, "ro", view, "One/One v01.cbz", _series(database))
    adopt(database, "ro", view, "Pages/Vol 1", "manga-1")
    # The same moment, through a protocol that keeps whole seconds only.
    os.utime(folder / files[0], ns=(1_700_000_001 * 10**9,) * 2)
    mounts = tmp_path / "mountinfo"
    monkeypatch.setattr(readonly_guard, "MOUNTINFO", mounts)

    def mount(library: str, collection: str) -> None:
        lines = ["1 0 0:1 / / rw - overlay overlay rw"]
        for number, (point, (shown, source)) in enumerate(
            {folder: library.split("|"), view: collection.split("|")}.items(), start=40
        ):
            lines.append(f"{number} 1 0:{number} {shown} {point} rw - {source} rw")
        mounts.write_text("\n".join(lines) + "\n")

    return SimpleNamespace(
        database=database,
        service=service,
        folder=folder,
        view=view,
        mount=mount,
        guard=lambda: readonly_guard.ReadOnlyGuard(database).protection(),
    )


def _series(database) -> str:
    database.upsert_manga(manga(), "en", "none")
    return "manga-1"


@pytest.mark.parametrize(
    ("library", "collection"),
    [
        # One export, mounted twice; a folder below it; and the folder above.
        ("/|nfs4 nas.local:/volume/manga", "/|nfs4 nas.local:/volume/manga"),
        ("/manga|nfs4 nas.local:/volume", "/|nfs4 NAS.local:/volume/manga"),
        ("/|nfs nas.local:/", "/|nfs nas.local:/"),
        ("/|cifs //nas.local/media/manga", "/manga|cifs //NAS.local/Media"),
        ("/manga|cifs //nas.local/media/manga", "/manga|smb3 //nas.local/media"),
        # Nothing to compare: other protocol, other name of the server, two shares.
        ("/|cifs //nas.local/manga", "/|nfs4 nas.local:/volume/manga"),
        ("/|nfs4 192.0.2.7:/volume/manga", "/|nfs4 nas.local:/volume/manga"),
        ("/|cifs //nas.local/manga", "/|cifs //nas.local/media/manga"),
        ("/|cifs //nas.local/media/Manga", "/|cifs //nas.local/media/manga"),
        ("/|fuse.sshfs nas.local:/manga", "/|fuse.sshfs reader@nas.local:/manga"),
        ("/|9p none", "/|9p none"),
    ],
)
@pytest.mark.parametrize("available", [True, False])
def test_separate_network_mounts_keep_the_files(
    mounted, library, collection, available
):
    mounted.mount(library, collection)
    mounted.guard()  # one look at both, as every start takes
    if not available:
        mounted.view.rename(mounted.view.with_name("gone"))
    guard = mounted.guard()
    book = mounted.folder / "One/One v01.cbz"
    extra = mounted.folder / "One/Extras.cbz"
    with pytest.raises(AdoptedFileProtected):
        guard.refuse_adopted([book])
    assert guard.adopted(mounted.folder / "Pages/Vol 1/1.jpg")
    assert not guard.adopted(extra)
    assert not guard.untracked_allowed(extra)
    assert guard.owned(mounted.folder / "One/cover.jpg")
    mounted.service.roots.add(str(mounted.folder), share_readonly=True)
    assert mounted.service.library_orphans()["count"] == 0
    # What Tankarr writes there itself stays its own.
    own = mounted.folder / "One/poster.jpg"
    own.write_bytes(b"ours")
    mounted.service.readonly_guard.record([own])
    assert not mounted.guard().owned(own)


@pytest.mark.parametrize(
    ("library", "collection"),
    [
        ("/|nfs4 nas.local:/volume/mine", "/|nfs4 nas.local:/volume/manga"),
        ("/|cifs //nas.local/media/mine", "/|cifs //nas.local/media/manga"),
        ("/|nfs4 nas.local:/volume/manga2", "/|nfs4 nas.local:/volume/manga"),
        # One of them is a local disk.
        ("/|ext4 /dev/sda1", "/|nfs4 nas.local:/volume/manga"),
    ],
)
def test_separate_storage_is_still_cleaned(mounted, library, collection):
    mounted.mount(library, collection)
    guard = mounted.guard()
    assert guard.untracked_allowed(mounted.folder / "One/Extras.cbz")
    assert not guard.owned(mounted.folder / "One/cover.jpg")


def test_the_read_only_library_cannot_go_while_a_folder_relies_on_it(world):
    libraries = ReadOnlyLibraries(world.service.settings, world.database, world.service)
    add_readonly_root(world.database, "inner", world.view / "Owned")
    libraries.remove_root("inner")  # the outer library still covers it
    with pytest.raises(ReadOnlyLibraryError, match="shares its files"):
        libraries.remove_root("ro")
    world.service.roots.remove(world.root_id)
    assert libraries.remove_root("ro")["volumes_forgotten"] == 2


def test_a_read_only_library_is_not_a_second_view_of_other_folders(world, monkeypatch):
    from tankarr import readonly_libraries

    settings = world.service.settings
    libraries = ReadOnlyLibraries(settings, world.database, world.service)
    second = world.main.parent / "second view"
    (second / "books").mkdir(parents=True)
    for shown in (settings.data_dir, world.main):
        monkeypatch.setattr(
            readonly_libraries, "same_storage", lambda _path, other: other == shown
        )
        with pytest.raises(ReadOnlyLibraryError, match="cannot overlap"):
            libraries.add_root(str(second))
    monkeypatch.setattr(
        readonly_libraries, "same_storage", lambda _path, other: other == world.folder
    )
    assert libraries.add_root(str(second))["path"] == str(second)


def test_a_shared_folder_is_added_and_edited_on_purpose(installation):
    client, path = installation.client, installation.path
    folder = path / "storage" / "manga"
    folder.mkdir(parents=True)
    (path / "collections").symlink_to(path / "storage")
    (folder / "Theirs.cbz").write_bytes(b"theirs")
    database = installation.app.state.database
    add_readonly_root(database, "ro", path / "collections" / "manga")
    request = {"path": str(folder), "categories": ["manga"]}
    refused = client.post("/api/library/roots", json=request)
    assert refused.status_code == 409
    assert "read-only library" in refused.json()["detail"]
    added = client.post("/api/library/roots", json={**request, "share_readonly": True})
    assert added.status_code == 201, added.text
    address = f"/api/library/roots/{added.json()['id']}"
    edited = client.put(address, json={"label": "Renamed", "categories": []})
    assert (edited.status_code, edited.json()["label"]) == (200, "Renamed")
    assert client.get("/api/library/orphans").json()["count"] == 0
    kept = client.delete("/api/readonly-libraries/ro")
    assert kept.status_code == 409 and "shares its files" in kept.json()["detail"]
    # The flag is about read-only libraries only.
    client.delete(address)
    for other in (path / "library", path / "data"):
        inside = other / "inside"
        inside.mkdir(parents=True)
        response = client.post(
            "/api/library/roots", json={"path": str(inside), "share_readonly": True}
        )
        assert response.status_code == 409
