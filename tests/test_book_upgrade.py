from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tankarr.chapter_map import entries_from_releases
from tankarr.config import Settings
from tankarr.monitor import ReleaseMonitor
from tankarr.users import UserStore
from tests.test_deletion import (
    _pages_cbz,
    add_downloaded_chapter,
    chapter,
    make_service,
    manga,
)


def _series_with_book_one_as_chapters(tmp_path: Path):
    database, service, _komga = make_service(tmp_path)
    manga_data = manga()
    database.upsert_manga(manga_data, "en", "all")
    for number in ("1", "2"):
        row = {**chapter(f"c{number}", number), "volume": None}
        add_downloaded_chapter(database, tmp_path / "library", manga_data, row)
    database.replace_chapter_map(
        "manga-1",
        "operator",
        entries_from_releases(
            [{"volume": "1", "chapter": "1-2"}, {"volume": "2", "chapter": "3-4"}]
        ),
    )
    return database, service


def test_a_book_held_only_as_chapters_is_found(tmp_path: Path):
    _database, service = _series_with_book_one_as_chapters(tmp_path)

    # Book 2 has no chapters on disk: it is simply missing, not a placeholder.
    assert service.chapter_covered_books("manga-1") == [1]


def _monitor(tmp_path, database, service, *, enabled=True):
    hunted: list[tuple[str, list[int]]] = []

    async def hunt_books(manga, data, missing):
        hunted.append((str(manga["id"]), list(missing)))
        return {"grabbed": [{"volume": missing[0]}], "errors": []}

    monitor = SimpleNamespace(
        settings=Settings(
            data_dir=tmp_path / "data",
            library_dir=tmp_path / "library",
            book_upgrade_enabled=enabled,
        ),
        database=database,
        service=service,
        torrents=SimpleNamespace(
            prowlarr=SimpleNamespace(enabled=True, configured=True),
            direct_available=False,
        ),
        _book_upgrade_attempts={},
        _hunt_books=hunt_books,
    )
    monitor._proven_whole_books = lambda manga_id, items: (
        ReleaseMonitor._proven_whole_books(monitor, manga_id, items)
    )
    return monitor, hunted


@pytest.mark.asyncio
async def test_book_upgrade_is_opt_in(tmp_path: Path):
    database, service = _series_with_book_one_as_chapters(tmp_path)
    monitor, hunted = _monitor(tmp_path, database, service, enabled=False)

    assert await ReleaseMonitor.upgrade_chapters_to_books(monitor) == 0
    assert hunted == []


@pytest.mark.asyncio
async def test_book_upgrade_hunts_the_book_once_per_cooldown(tmp_path: Path):
    database, service = _series_with_book_one_as_chapters(tmp_path)
    monitor, hunted = _monitor(tmp_path, database, service)

    assert await ReleaseMonitor.upgrade_chapters_to_books(monitor) == 1
    assert await ReleaseMonitor.upgrade_chapters_to_books(monitor) == 0
    assert hunted == [("manga-1", [1])]
    # The chapters stay: replacing them is the duplicate cleanup's call.
    assert all(
        row["downloaded"]
        for row in database.list_chapters("manga-1", "en")
        if row["id"] in {"c1", "c2"}
    )


def test_book_upgrade_is_off_by_default(tmp_path: Path):
    assert (
        Settings(
            data_dir=tmp_path / "data", library_dir=tmp_path / "library"
        ).book_upgrade_enabled
        is False
    )


# End to end: candidate selection, the book's import, verified retirement.
# Chapter n holds pages with seeds 100n..100n+7; a book holds the pages of
# the chapters it really contains.

_BOOKS = {
    "1": ("1", "2"),
    "2": ("3", "4"),
    "3": ("5", "6"),
    "4": ("7", "8"),
    "6": ("11", "12"),
}


def _seeds(number: str) -> list[int]:
    return list(range(100 * int(number), 100 * int(number) + 8))


def _upgrade_series(tmp_path: Path):
    database, service, _komga = make_service(tmp_path)
    manga_data = manga()
    library = tmp_path / "library"
    database.upsert_manga(manga_data, "en", "all")
    paths: dict[str, Path] = {}
    for numbers in _BOOKS.values():
        for number in numbers:
            row = {**chapter(f"c{number}", number), "volume": None}
            paths[number], _ = add_downloaded_chapter(
                database, library, manga_data, row
            )
            _pages_cbz(paths[number], _seeds(number))
    database.replace_chapter_map(
        "manga-1",
        "operator",
        entries_from_releases(
            [
                {"volume": volume, "chapter": f"{numbers[0]}-{numbers[1]}"}
                for volume, numbers in _BOOKS.items()
            ]
        ),
    )
    return database, service, manga_data, library, paths


def _import_book(database, library: Path, volume: str, seeds: list[int] | None):
    """What a verified import leaves behind: a downloaded volume release."""

    row = {**chapter(f"vol-{volume}", volume), "provider": "mangapill", "volume": None}
    database.upsert_chapters("manga-1", [row])
    with database.connect() as connection:
        connection.execute(
            "UPDATE chapter_release SET volume=?, chapter=NULL, release_unit='volume' "
            "WHERE id=?",
            (volume, f"vol-{volume}"),
        )
    path = library / "Example (Unknown Author)" / f"Example - v00{volume} [en].cbz"
    if seeds is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not a readable book")
    else:
        _pages_cbz(path, seeds)
    database.mark_chapter_downloaded(f"vol-{volume}", path)
    return path


def _readable(database, paths, numbers) -> bool:
    return all(
        paths[number].exists() and database.get_chapter(f"c{number}")["downloaded"]
        for number in numbers
    )


@pytest.mark.asyncio
async def test_book_upgrade_end_to_end_keeps_chapters_until_the_book_is_proven(
    tmp_path: Path,
):
    database, service, _manga, library, paths = _upgrade_series(tmp_path)
    # Book 3: the operator excluded it. Book 4: a pack is already downloading.
    database.set_volume_monitor_override("manga-1", "3", "ignored")
    database.create_torrent_download(
        "manga-1",
        {
            "id": "release-4",
            "provider": "prowlarr",
            "info_hash": "0123456789abcdef0123456789abcdef01234567",
            "title": "Example v04 (Digital)",
            "category": "books",
            "language": "en",
            "size_bytes": 1024,
            "source_url": "https://indexer.example.test/release-4",
            "volume": "4",
        },
    )
    assert service.chapter_covered_books("manga-1") == [1, 2, 3, 4, 6]

    # An active automatic assembly will make these books: nothing to hunt.
    assembling, hunted = _monitor(tmp_path, database, service)
    assembling.settings.assemble_books_automatically = True
    assert await ReleaseMonitor.upgrade_chapters_to_books(assembling) == 0
    assert hunted == []

    monitor, hunted = _monitor(tmp_path, database, service)
    await ReleaseMonitor.upgrade_chapters_to_books(monitor)
    assert hunted == [("manga-1", [1, 2, 6])]

    # The books arrive. Book 1 holds both chapters; book 2 lacks chapter 4's
    # pages; book 6 cannot be read, so nothing can be verified.
    book_1 = _import_book(database, library, "1", _seeds("1") + _seeds("2"))
    _import_book(database, library, "2", [*_seeds("3"), 900, 901, 902])
    _import_book(database, library, "6", None)
    # A bookmark on page 3 of chapter 3, in the incomplete book.
    database.save_reader_bookmark("manga-1", "c3", page_index=2, user_id=1)

    outcome = await ReleaseMonitor.retire_duplicate_chapter_files(monitor)

    assert outcome["deleted"] == 2
    assert not paths["1"].exists() and not paths["2"].exists() and book_1.exists()
    # Coverage or verification failed: every chapter of those books stays.
    assert _readable(database, paths, ["3", "4", "11", "12"])
    # Not replaced at all: excluded, pending.
    assert _readable(database, paths, ["5", "6", "7", "8"])
    bookmark = database.reader_bookmark("manga-1", user_id=1)
    assert (bookmark["chapter_id"], bookmark["page_index"]) == ("c3", 2)

    # A complete book 2 replaces the incomplete one; the bookmark follows
    # its page into the book.
    _import_book(database, library, "2", _seeds("3") + _seeds("4"))
    database.save_reader_bookmark("manga-1", "c4", page_index=5, user_id=1)
    UserStore(database).create_local("reader", "fixture-password")
    database.save_reader_bookmark("manga-1", "c3", page_index=2, user_id=2)

    outcome = await ReleaseMonitor.retire_duplicate_chapter_files(monitor)

    assert outcome["deleted"] == 2
    assert not paths["3"].exists() and not paths["4"].exists()
    assert _readable(database, paths, ["11", "12"])
    bookmark = database.reader_bookmark("manga-1", user_id=1)
    assert (bookmark["chapter_id"], bookmark["page_index"]) == ("vol-2", 8 + 5)
    other = database.reader_bookmark("manga-1", user_id=2)
    assert (other["chapter_id"], other["page_index"]) == ("vol-2", 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True])
async def test_verified_import_preserves_every_page_and_bookmark(
    tmp_path, monkeypatch, complete
):
    from tankarr.importer import LibraryImporter

    db, service, _, _, paths = _upgrade_series(tmp_path)
    service.settings.ensure_directories()
    service.settings.book_upgrade_enabled = True
    monitor, _ = _monitor(tmp_path, db, service)
    db.save_reader_bookmark("manga-1", "c1", page_index=6, user_id=1)
    first = _seeds("1") if complete else _seeds("1")[:4] + [600, 601, 602, 603]
    content = tmp_path / "pack"
    _pages_cbz(content / "Example v01.cbz", first + _seeds("2"))
    monkeypatch.setattr(
        "tankarr.importer.audit_english_pages",
        lambda pages, **kwargs: {
            "verdict": "confirmed",
            "sampled_pages": len(pages),
            "foreign_letter_count": 0,
        },
    )
    result = await LibraryImporter(
        service.settings, db, service
    ).import_torrent_download(
        {
            "manga_id": "manga-1",
            "language": "en",
            "source": "nyaa",
            "title": "Example [English]",
            "category": "Literature English-translated",
            "source_url": "https://example.test/release",
            "info_hash": "a" * 40,
        },
        content,
        automatic_decision=True,
    )
    assert result["books"] == 1
    (book,) = [
        r
        for r in db.list_chapters("manga-1", "en")
        if r["release_unit"] == "volume" and r["downloaded"]
    ]
    assert Path(book["library_path"]).is_file()
    assert _readable(db, paths, ["1", "2"])
    outcome = await ReleaseMonitor.retire_duplicate_chapter_files(monitor)
    bookmark = db.reader_bookmark("manga-1", user_id=1)
    if complete:
        assert outcome["deleted"] == 2
        assert bookmark["chapter_id"] == book["id"]
    else:
        assert outcome["deleted"] == 0
        assert _readable(db, paths, ["1", "2"])
        assert bookmark["chapter_id"] == "c1"
    assert bookmark["page_index"] == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem", ["partial", "reordered", "corrupt", "reused", "ambiguous"]
)
async def test_incomplete_coverage_keeps_entire_volume(tmp_path, problem):
    import zipfile

    db, service, _, library, paths = _upgrade_series(tmp_path)
    monitor, _ = _monitor(tmp_path, db, service)
    first = _seeds("1")
    if problem == "partial":
        first = first[:4] + [600, 601, 602, 603]
    elif problem == "reordered":
        first.reverse()
    elif problem == "reused":
        _pages_cbz(paths["1"], [first[0]] + first)
    elif problem == "ambiguous":
        first += first
    elif problem == "corrupt":
        with zipfile.ZipFile(paths["1"], "a") as archive:
            archive.writestr("009.png", b"unreadable")
    _import_book(db, library, "1", first + _seeds("2"))
    db.save_reader_bookmark("manga-1", "c1", page_index=6, user_id=1)
    result = await ReleaseMonitor.retire_duplicate_chapter_files(monitor)
    assert result["deleted"] == 0
    assert _readable(db, paths, ["1", "2"])
    bookmark = db.reader_bookmark("manga-1", user_id=1)
    assert (bookmark["chapter_id"], bookmark["page_index"]) == ("c1", 6)


@pytest.mark.asyncio
async def test_book_changed_after_proof_restores_sources(tmp_path, monkeypatch):
    db, service, _, library, paths = _upgrade_series(tmp_path)
    monitor, _ = _monitor(tmp_path, db, service)
    book = _import_book(db, library, "1", _seeds("1") + _seeds("2"))
    db.save_reader_bookmark("manga-1", "c2", page_index=4, user_id=1)
    stage = service._stage_library_files

    def replace_book(*args, **kwargs):
        quarantine = stage(*args, **kwargs)
        book.write_bytes(b"replaced")
        return quarantine

    monkeypatch.setattr(service, "_stage_library_files", replace_book)
    outcome = await ReleaseMonitor.retire_duplicate_chapter_files(monitor)
    assert book.read_bytes() == b"replaced"
    assert outcome["deleted"] == 0
    assert _readable(db, paths, ["1", "2"])
    bookmark = db.reader_bookmark("manga-1", user_id=1)
    assert (bookmark["chapter_id"], bookmark["page_index"]) == ("c2", 4)


@pytest.mark.asyncio
async def test_series_cleanup_cannot_bypass_book_proof(tmp_path):
    db, service, _, library, paths = _upgrade_series(tmp_path)
    service.settings.book_upgrade_enabled = True
    service.settings.retire_redundant_chapters = "on"
    _import_book(db, library, "1", _seeds("1")[:4] + _seeds("2"))
    outcome = await service.retire_redundant_chapter_files("manga-1")
    assert outcome["deleted"] == 0
    assert outcome["reason"] == "book upgrades use verified duplicate cleanup"
    assert _readable(db, paths, ["1", "2"])


@pytest.mark.asyncio
async def test_every_users_bookmark_follows_into_another_edition(tmp_path):
    """Without a page-by-page proof the pages are compared, per bookmark."""

    db, service, _, library, _ = _upgrade_series(tmp_path)
    # Three pages in front that no chapter file has.
    book = [700, 701, 702, *_seeds("1"), *_seeds("2")]
    _import_book(db, library, "1", book)
    users = UserStore(db)
    places = {1: ("c1", 6), 2: ("c2", 4), 3: ("c2", 1)}
    for user_id, (release, page) in places.items():
        if user_id > 1:
            users.create_local(f"reader-{user_id}", "fixture-password")
        db.save_reader_bookmark("manga-1", release, page_index=page, user_id=user_id)
    async with service._mutation_lock:
        outcome = service._delete_duplicate_chapter_files_locked("manga-1")
    assert outcome["chapters_reset"] == 2
    moved = {
        user_id: db.reader_bookmark("manga-1", user_id=user_id) for user_id in places
    }
    length = len(_seeds("1"))
    assert {
        user_id: (item["chapter_id"], item["page_index"])
        for user_id, item in moved.items()
    } == {1: ("vol-1", 9), 2: ("vol-1", 3 + length + 4), 3: ("vol-1", 3 + length + 1)}


def _spread_book(path: Path, front_spread: int, seeds: list[int]) -> None:
    """A book whose first page is a double-page spread, then single pages."""

    import io
    import random

    from PIL import Image, ImageDraw

    _pages_cbz(path, seeds)
    rng = random.Random(front_spread)
    image = Image.new("L", (600, 450), 255)
    draw = ImageDraw.Draw(image)
    for _ in range(20):
        x0, y0 = rng.randrange(540), rng.randrange(380)
        draw.rectangle((x0, y0, x0 + 60, y0 + 60), fill=rng.randrange(0, 120))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    with zipfile.ZipFile(path, "a") as archive:
        archive.writestr("000.png", buffer.getvalue())


@pytest.mark.asyncio
async def test_a_spread_before_the_bookmark_does_not_move_it_too_far(tmp_path):
    """A spread is one page and two signatures: the bookmark went to the
    signature's position, one page too far for every spread before it."""

    from tankarr.content_alignment import page_signatures_with_pages

    db, service, _, library, _ = _upgrade_series(tmp_path)
    path = _import_book(db, library, "1", [*_seeds("1"), *_seeds("2")])
    _spread_book(path, 700, [*_seeds("1"), *_seeds("2")])
    signatures, pages = page_signatures_with_pages(path)
    assert len(signatures) == len(pages) == 1 + 1 + 16
    assert pages[:3] == [0, 0, 1]
    db.save_reader_bookmark("manga-1", "c1", page_index=6, user_id=1)
    async with service._mutation_lock:
        service._delete_duplicate_chapter_files_locked("manga-1")
    moved = db.reader_bookmark("manga-1", user_id=1)
    assert (moved["chapter_id"], moved["page_index"]) == ("vol-1", 1 + 6)
