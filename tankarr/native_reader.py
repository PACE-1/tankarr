"""Small CBZ reader backed by Tankarr's existing library and database.

Books adopted from a read-only library are streamed from their original path:
CBZ/ZIP archives and folders of pages, opened for reading only.
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import stat as stat_module
import time
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from PIL import Image
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from tankarr.access import CurrentUser, Principal
from tankarr.anilist_progress import reader_state
from tankarr.archive import archive_page_key, is_junk_name
from tankarr.config import Settings
from tankarr.content_limit import visible_series
from tankarr.database import ADOPTED_PROVIDER, Database
from tankarr.library_roots import LibraryRoots
from tankarr.reader_index import (
    alternate_ids,
    indexes,
    navigation,
    without_chapters,
)
from tankarr.reader_page_cache import ReaderPageCache
from tankarr.reading_direction import infer_reading_direction
from tankarr.requester_view import requester_book
from tankarr.series_form import _is_webtoon

IMAGE_SUFFIXES = {".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"}
MAX_PAGE_BYTES = 64 * 1024 * 1024
# A rename moves the file first and its database row an instant later. These
# are the waits, in seconds, for a book caught between the two.
MOVE_PAUSES = (0.0, 0.1, 0.4)


class ReaderPreference(BaseModel):
    """How one user reads one series; None follows the series' own setting."""

    display_mode: Literal["manga", "webtoon"] | None = None
    reading_direction: Literal["ltr", "rtl"] | None = None


@dataclass(frozen=True, slots=True)
class BookAccess:
    """The checked ways to a book, shared with the OPDS catalogue."""

    #: ``(release, path, page names)`` of a book in the library, or a 404.
    book: Callable[[str], tuple[dict[str, Any], Path, tuple[str, ...]]]
    #: ``(read, close, etag, media type)`` of one page.
    open_page: Callable[[str, int], tuple[Callable, Callable, str, str]]
    #: Runs a function that opens a book while it may be moved.
    settled: Callable[..., Any]
    #: How many pages may be held in memory together.
    page_reads: asyncio.Semaphore


class NativeReaderLibrary:
    """No-op library adapter: Tankarr already owns the reader catalogue."""

    standalone = True
    configured = True
    gates_readiness = False

    @staticmethod
    def result(*, requested: bool = False) -> dict[str, Any]:
        return {
            "configured": True,
            "requested": requested,
            "triggered": False,
            "reader_independent": True,
            "ready": True,
            "reason": "Tankarr reads its managed files directly",
        }

    async def scan(self, relative_paths=None) -> dict[str, Any]:
        return self.result(requested=bool(tuple(relative_paths or ())))

    async def ensure_present(self, relative_paths) -> dict[str, Any]:
        paths = tuple(relative_paths)
        return {
            **self.result(),
            "expected_books": len(paths),
            "matched_expected_books": len(paths),
            "missing_books": 0,
        }

    async def prepare_for_moves(self) -> dict[str, Any]:
        return self.result()

    async def reconcile_deleted(
        self, relative_paths, *, safety_check=None
    ) -> dict[str, Any]:
        if safety_check is not None:
            safety_check()
        paths = tuple(relative_paths)
        return {
            **self.result(requested=bool(paths)),
            "purged": False,
            "paths": len(paths),
        }


def _natural_key(value: str) -> tuple[object, ...]:
    return tuple(
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"(\d+)", value)
    )


@lru_cache(maxsize=256)
def _cached_page_names(path: str, mtime_ns: int, size: int) -> tuple[str, ...]:
    with zipfile.ZipFile(path) as archive:
        info = os.fstat(archive.fp.fileno())
        if (info.st_mtime_ns, info.st_size) != (mtime_ns, size):
            # Moved between the two calls: never file one book under another.
            raise FileNotFoundError(path)
        return archive_page_names(archive)


def archive_page_names(archive: zipfile.ZipFile) -> tuple[str, ...]:
    """The actual CBZ pages in reader order, without consulting the path cache."""
    pages = [
        item.filename
        for item in archive.infolist()
        if not item.is_dir()
        and not item.filename.startswith(".")
        and not is_junk_name(item.filename)
        and Path(item.filename).suffix.casefold() in IMAGE_SUFFIXES
    ]
    # Chapter folders by number, decimals included: "ch4.1/" after "ch004/".
    return tuple(sorted(pages, key=archive_page_key))


def _book_path(
    settings: Settings, release: dict[str, Any], database: Database | None = None
) -> Path:
    if release.get("provider") == ADOPTED_PROVIDER and database is not None:
        from tankarr.readonly_libraries import (
            AdoptedBookUnavailable,
            adopted_book_location,
        )

        if not release.get("downloaded"):
            raise HTTPException(status_code=404, detail="This book is not owned")
        try:
            path, _format = adopted_book_location(database, str(release["id"]))
        except AdoptedBookUnavailable as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        return path
    raw = release.get("library_path")
    if not release.get("downloaded") or not raw:
        raise HTTPException(status_code=404, detail="This book is not in the library")
    source = Path(str(raw))
    root = settings.library_dir.resolve()
    path = source.resolve()
    if not path.is_relative_to(root) and (
        database is None or LibraryRoots(settings, database).holding(path) is None
    ):
        raise HTTPException(status_code=403, detail="Unsafe library path")
    if source.is_symlink() or not path.is_file():
        raise HTTPException(status_code=404, detail="The library file is unavailable")
    if path.suffix.casefold() != ".cbz":
        raise HTTPException(
            status_code=415, detail="The built-in reader supports CBZ books"
        )
    return path


@lru_cache(maxsize=256)
def _cached_folder_page_names(path: str, mtime_ns: int) -> tuple[str, ...]:
    del mtime_ns
    pages = [
        entry.name
        for entry in Path(path).iterdir()
        if not entry.name.startswith(".")
        and entry.suffix.casefold() in IMAGE_SUFFIXES
        and not entry.is_symlink()
        and entry.is_file()
    ]
    return tuple(sorted(pages, key=_natural_key))


def _page_names(path: Path) -> tuple[str, ...]:
    stat = path.stat()
    if path.is_dir():
        # A folder of pages adopted in place: listed, never changed.
        try:
            pages = _cached_folder_page_names(str(path), stat.st_mtime_ns)
        except OSError as exc:
            raise HTTPException(
                status_code=422, detail="The folder of pages cannot be read"
            ) from exc
        if not pages:
            raise HTTPException(
                status_code=422, detail="The folder has no readable pages"
            )
        return pages
    try:
        pages = _cached_page_names(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, zipfile.BadZipFile) as exc:
        raise HTTPException(
            status_code=422, detail="The CBZ archive is invalid"
        ) from exc
    if not pages:
        raise HTTPException(
            status_code=422, detail="The CBZ archive has no readable pages"
        )
    return pages


def _number_key(value: object) -> tuple[int, float, str]:
    text = str(value or "").strip()
    try:
        return (0, float(text), text)
    except ValueError:
        return (1, 0.0, text.casefold())


def _release_key(release: dict[str, Any]) -> tuple[object, ...]:
    unit = str(release.get("release_unit") or "chapter")
    return (
        _number_key(release.get("volume")),
        0 if unit == "volume" else 1,
        _number_key(release.get("chapter")),
        str(release.get("publish_at") or ""),
        str(release.get("id") or ""),
    )


def book_label(release: dict[str, Any]) -> str:
    if str(release.get("release_unit") or "chapter") == "volume" and release.get(
        "volume"
    ):
        return f"Volume {release['volume']}"
    if release.get("chapter"):
        return f"Chapter {release['chapter']}"
    if release.get("volume"):
        return f"Volume {release['volume']}"
    return str(release.get("title") or "Book")


def _ordered_releases(releases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if all(str(item.get("release_unit") or "chapter") != "volume" for item in releases):
        # Partial book maps and webtoon seasons must never reorder chapters.
        return sorted(
            releases,
            key=lambda item: (
                _number_key(item.get("canonical_chapter") or item.get("chapter")),
                str(item.get("id") or ""),
            ),
        )
    return sorted(releases, key=_release_key)


def _looks_like_vertical_strip(path: Path, pages: tuple[str, ...]) -> bool:
    """Use image headers only; metadata remains the stronger signal."""

    samples = pages[: min(3, len(pages))]
    tall = 0
    if path.is_dir():
        try:
            for name in samples:
                with Image.open(path / name) as image:
                    width, height = image.size
                if width > 0 and height / width >= 2.2:
                    tall += 1
        except (OSError, ValueError):
            return False
        return bool(samples) and tall * 2 >= len(samples)
    try:
        with zipfile.ZipFile(path) as archive:
            for name in samples:
                with archive.open(name) as source, Image.open(source) as image:
                    width, height = image.size
                if width > 0 and height / width >= 2.2:
                    tall += 1
    except (OSError, ValueError, zipfile.BadZipFile):
        return False
    return bool(samples) and tall * 2 >= len(samples)


def _reader_mode(
    settings: Settings,
    manga: dict[str, Any],
    path: Path,
    pages: tuple[str, ...],
) -> tuple[str, str]:
    override = str(manga.get("reader_mode_override") or "").casefold()
    if override in {"manga", "webtoon"}:
        return override, "series"
    configured = str(settings.reader_display_mode or "auto").casefold()
    if configured in {"manga", "webtoon"}:
        return configured, "global"
    metadata = manga.get("metadata") or {}
    # Manhua/Manhwa describe the work's origin, not a vertical page layout.
    # Use the same explicit webtoon evidence as the series shelf; otherwise
    # inspect the pages before choosing a scrolling reader.
    if _is_webtoon(metadata):
        return "webtoon", "metadata"
    if str(metadata.get("content_kind") or "").casefold() == "manga":
        return "manga", "metadata"
    if _looks_like_vertical_strip(path, pages):
        return "webtoon", "page_shape"
    return "manga", "automatic"


def _reader_direction(manga: dict[str, Any], display_mode: str) -> str:
    if display_mode == "webtoon":
        return "ltr"
    override = str(manga.get("reader_direction_override") or "").casefold()
    if override in {"ltr", "rtl"}:
        return override
    metadata = manga.get("metadata") or {}
    direction = str(metadata.get("reading_direction") or "").strip().casefold()
    if direction in {"left_to_right", "left-to-right", "ltr"}:
        return "ltr"
    if direction in {"right_to_left", "right-to-left", "rtl"}:
        return "rtl"
    return (
        infer_reading_direction(
            metadata.get("original_language") or manga.get("original_language"),
            work_type=metadata.get("work_type"),
            content_kind=metadata.get("content_kind"),
        )
        or "rtl"
    )


def readable_releases(database: Database, manga_id: str) -> list[dict[str, Any]]:
    """Managed books with a library file, then books adopted in a readable format."""

    from tankarr.readonly_libraries import readable_adopted_releases

    releases = [
        item
        for item in database.list_downloaded_chapters([manga_id])
        if item.get("library_path")
    ]
    releases.extend(readable_adopted_releases(database, [manga_id]))
    hidden = alternate_ids(releases, indexes(database.path.parent))
    return _ordered_releases([r for r in releases if r["id"] not in hidden])


def native_reader_link(
    database: Database, manga_id: str, *, user_id: int
) -> dict[str, Any]:
    manga = database.get_manga(manga_id, include_logical_counts=False)
    releases = readable_releases(database, manga_id)
    books = [
        {
            "chapter_id": str(item["id"]),
            "book_id": str(item["id"]),
            "label": book_label(item),
            "unit": str(item.get("release_unit") or "chapter"),
            "volume": item.get("volume") or None,
            "url": f"#/reader/{item['id']}",
        }
        for item in releases
    ]
    bookmark = database.reader_bookmark(manga_id, user_id=user_id)
    resume = None
    if bookmark:
        resume = {
            "chapter_id": str(bookmark["chapter_id"]),
            "page_index": int(bookmark["page_index"]),
            "label": book_label(bookmark),
            "url": f"#/reader/{bookmark['chapter_id']}?page={int(bookmark['page_index']) + 1}",
        }
    first_url = books[0]["url"] if books else None
    return {
        "reader": "tankarr",
        "label": "Tankarr",
        "configured": True,
        "available": bool(books),
        "url": resume["url"] if resume else first_url,
        "title": manga.get("title"),
        "matched_books": len(books),
        "managed_books": len(books),
        "books": books,
        "bookmark": resume,
        **({} if books else {"reason": "No downloaded CBZ books are available"}),
    }


@dataclass(frozen=True)
class NativeReaderRoutes:
    """The built-in reader's operations, for the API of the Tankarr Reader app."""

    read_book: Callable[[str, Principal], Any]
    read_page: Callable[..., Awaitable[Response]]
    list_bookmarks: Callable[[Principal], list[dict[str, Any]]]
    save_bookmark: Callable[[str, dict[str, object], Principal], dict[str, Any]]
    delete_bookmark: Callable[[str, Principal], Response]


def register_native_reader_routes(
    app: FastAPI, settings: Settings, database: Database
) -> tuple[BookAccess, NativeReaderRoutes]:
    # Bound decompression memory while allowing nearby pages to load together.
    page_reads = asyncio.Semaphore(2)
    smaller = ReaderPageCache(settings.data_dir / "cache" / "reader-pages", settings)

    @app.get("/api/reader/bookmarks")
    def list_bookmarks(user: CurrentUser):
        visible = visible_series(database, user)
        return [
            {
                "manga_id": item["manga_id"],
                "manga_title": item["manga_title"],
                "manga_cover_url": item["manga_cover_url"],
                "chapter_id": item["chapter_id"],
                "label": book_label(item),
                "page_index": item["page_index"],
                "updated_at": item["updated_at"],
                "url": f"#/reader/{item['chapter_id']}?page={item['page_index'] + 1}",
            }
            for item in database.list_reader_bookmarks(user_id=user.user_id)
            if visible is None or str(item["manga_id"]) in visible
        ]

    def library_claim(release_id: str) -> tuple[Any, ...] | None:
        """Which file the library says this book is, at this moment."""

        try:
            release = database.get_chapter(release_id)
        except KeyError:
            return None
        return tuple(
            release.get(key) for key in ("downloaded", "library_path", "library_sha256")
        )

    def read_settled(
        release_id: str,
        read: Callable[[], Any],
        discard: Callable[[Any], None] = lambda _result: None,
    ) -> Any:
        """Read a book without waiting for the library lock.

        A scan or a rename can hold that lock for minutes. A path belongs to a
        book only while its row names it, and a row follows its file before
        another book can take the old path. So what was opened is the right
        book when the row reads the same before and after opening it; if not,
        the result is thrown away and read again. Runs in a worker thread.
        """

        for pause in (*MOVE_PAUSES, None):
            claim = library_claim(release_id)
            try:
                result = read()
            except HTTPException as exc:
                failure = exc
            except (FileNotFoundError, KeyError):
                failure = HTTPException(404, "The library file is unavailable")
            else:
                if library_claim(release_id) == claim:
                    return result
                discard(result)
                failure = HTTPException(503, "The book is being moved. Try again")
            moving = library_claim(release_id) != claim or (
                # File gone, row unchanged: only a running change explains it.
                failure.status_code in {404, 422}
                and app.state.service._mutation_lock.locked()
            )
            if pause is None or not moving:
                raise failure
            time.sleep(pause)

    def release_and_pages(
        release_id: str,
    ) -> tuple[dict[str, Any], Path, tuple[str, ...]]:
        try:
            release = database.get_chapter(release_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Book not found") from exc
        path = _book_path(settings, release, database)
        return release, path, _page_names(path)

    from tankarr.reader_workers import ReviewQueue

    workers = ReviewQueue(settings, database)
    app.state.reader_workers = workers

    @app.post("/api/reader/index/claim")
    def claim_review(payload: dict):
        return workers.claim(payload.get("engine"))

    @app.post("/api/reader/index/proposal")
    def submit_review(payload: dict):
        return workers.update(payload)

    @app.get("/api/reader/index")
    def index_status():
        from tankarr.reader_scan import inventory

        entries = indexes(settings.data_dir)
        rows = inventory(database)
        review = []
        indexed = 0
        skipped = 0
        for row in rows:
            entry = entries.get(row["library_sha256"])
            if navigation(row, entries):
                indexed += 1
            elif without_chapters(row, entries):
                skipped += 1
            elif isinstance(entry, dict) and entry.get("source") == "review":
                review.append(
                    {
                        "id": row["id"],
                        "series": row["series"],
                        "volume": row["volume"],
                        "suggested": bool(entry.get("suggested")),
                        "worker": entry.get("worker"),
                    }
                )
        return {
            "total": len(rows),
            "indexed": indexed,
            "single": skipped,
            "review": review,
            "pending": len(rows) - indexed - skipped - len(review),
        }

    @app.put("/api/reader/books/{release_id}/index")
    def replace_index(release_id: str, payload: dict):
        from tankarr.reader_scan import persist

        if settings.restored_safe_mode:
            raise HTTPException(409, "Read-only recovery")
        release, _, pages = release_and_pages(release_id)
        digest = release.get("library_sha256")
        if (
            not digest
            or payload.get("revision") != digest
            # An unknown page count (None) is not a changed book.
            or (int(release.get("pages") or 0) > 0 and len(pages) != release["pages"])
            or release["release_unit"] != "volume"
        ):
            raise HTTPException(409, "Book changed. Reopen the reader.")
        if not int(release.get("pages") or 0):
            # Counted now; the index and the audit compare against it.
            database.set_release_pages(release_id, len(pages))
        release["pages"] = len(pages)
        sections = payload.get("sections")
        entry = {"release_id": release_id, "pages": len(pages), "sections": sections}
        if sections == [] and payload.get("single") is True:
            result = {"source": "single", "worker": "manual"}
        elif sections == [] and payload.get("excluded") is True:
            result = {"source": "excluded", "worker": "manual"}
        elif navigation(release, {digest: entry}, len(pages)):
            result = {"source": "manual", "sections": sections}
        else:
            raise HTTPException(422, "Invalid chapter labels or page positions")
        existing = indexes(settings.data_dir).get(digest)
        if isinstance(existing, dict) and existing.get("alternates"):
            result["alternates"] = existing["alternates"]
        persist(settings.data_dir, release, result, manual=True)
        return {"ok": True}

    def reader_book(release_id: str, user_id: int):
        release, path, pages = release_and_pages(release_id)
        manga_id = str(release["manga_id"])
        manga = database.get_manga(manga_id, include_logical_counts=False)
        preference = database.reader_preference(manga_id, user_id=user_id)
        manga["reader_mode_override"] = (
            preference["display_mode"] or manga["reader_mode_override"]
        )
        manga["reader_direction_override"] = (
            preference["reading_direction"] or manga["reader_direction_override"]
        )
        display_mode, display_mode_source = _reader_mode(settings, manga, path, pages)
        reading_direction = _reader_direction(manga, display_mode)
        ordered = readable_releases(database, manga_id)
        ids = [str(item["id"]) for item in ordered]
        position = ids.index(release_id) if release_id in ids else -1
        entries = indexes(settings.data_dir)
        nav = navigation(release, entries, len(pages))
        digest = release.get("library_sha256")
        record = entries.get(digest)
        if release.get("release_unit") == "volume" and digest:
            nav["index_revision"] = digest
            if (
                isinstance(record, dict)
                and record.get("release_id") == release_id
                and record.get("pages") == len(pages)
                and record.get("source") == "review"
            ):
                nav["index_suggestions"] = record.get("suggested", [])

        label = book_label(release)
        if nav.get("chapter_span"):
            label += f" · Ch. {nav['chapter_span']}"
        bookmark = database.reader_bookmark(manga_id, user_id=user_id)
        page_index = (
            min(max(int(bookmark.get("page_index") or 0), 0), len(pages) - 1)
            if bookmark and bookmark.get("chapter_id") == release_id
            else 0
        )
        # Fails when the file left this path while it was being described.
        modified = path.stat().st_mtime_ns
        return {
            "release_id": release_id,
            # Another width means other images behind the same page addresses.
            "page_version": str(release.get("library_sha256") or f"{modified:x}")[:16]
            + (f"-w{smaller.max_width}" if smaller.max_width else ""),
            "manga_id": manga_id,
            "series_title": manga.get("title"),
            "book_title": label,
            **nav,
            "display_mode": display_mode,
            "display_mode_source": display_mode_source,
            "reading_direction": reading_direction,
            "preference": preference,
            "page_count": len(pages),
            "page_index": page_index,
            "anilist_progress": reader_state(database, user_id),
            "bookmarked": bool(bookmark and bookmark.get("chapter_id") == release_id),
            "bookmark_page_index": int(bookmark["page_index"])
            if bookmark and bookmark.get("chapter_id") == release_id
            else None,
            "previous_release_id": ids[position - 1] if position > 0 else None,
            "next_release_id": ids[position + 1]
            if 0 <= position and position + 1 < len(ids)
            else None,
        }

    def open_folder_page(path: Path, name: str):
        page = path / name
        try:
            info = page.lstat()
        except OSError as exc:
            raise HTTPException(status_code=404, detail="Page not found") from exc
        if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(info.st_mode):
            raise HTTPException(status_code=404, detail="Page not found")
        if info.st_size > MAX_PAGE_BYTES:
            raise HTTPException(status_code=413, detail="The page is too large")
        try:
            # Read-only: an adopted folder is never opened for writing.
            handle = page.open("rb")
        except OSError as exc:
            raise HTTPException(status_code=404, detail="Page not found") from exc
        etag = f'"{info.st_mtime_ns:x}-{info.st_ino:x}-{info.st_size:x}"'
        media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return handle.read, handle.close, etag, media_type

    def open_reader_page(release_id: str, page_index: int):
        _release, path, pages = release_and_pages(release_id)
        if page_index < 0 or page_index >= len(pages):
            raise HTTPException(status_code=404, detail="Page not found")
        name = pages[page_index]
        if path.is_dir():
            return open_folder_page(path, name)
        archive = None
        opened = False
        try:
            archive = zipfile.ZipFile(path)
            info = archive.getinfo(name)
            if info.file_size > MAX_PAGE_BYTES:
                raise HTTPException(status_code=413, detail="The page is too large")
            modified = os.fstat(archive.fp.fileno()).st_mtime_ns
            etag = f'"{modified:x}-{info.CRC:x}-{info.file_size:x}"'
            media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
            opened = True
            selected = archive
            return (lambda: selected.read(info)), archive.close, etag, media_type
        except (KeyError, OSError, zipfile.BadZipFile) as exc:
            raise HTTPException(
                status_code=422, detail="The CBZ archive is invalid"
            ) from exc
        finally:
            if archive is not None and not opened:
                archive.close()

    def update_reader_bookmark(manga_id: str, payload: dict[str, object], user_id: int):
        release_id = str(payload.get("release_id") or "")
        raw_page = payload.get("page_index")
        if isinstance(raw_page, bool) or not isinstance(raw_page, int) or raw_page < 0:
            raise HTTPException(
                status_code=400, detail="page_index must be a non-negative integer"
            )
        try:
            release, _path, pages = read_settled(
                release_id, lambda: release_and_pages(release_id)
            )
            if str(release["manga_id"]) != manga_id or raw_page >= len(pages):
                raise KeyError(release_id)
            # One write transaction checks that the book is still there and
            # saves: a book retired meanwhile has already moved its bookmark.
            with database.write_snapshot():
                return database.save_reader_bookmark(
                    manga_id, release_id, page_index=raw_page, user_id=user_id
                )
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Book not found in this series"
            ) from exc

    @app.get("/api/reader/books/{release_id}")
    def read_book(release_id: str, user: CurrentUser):
        book = read_settled(release_id, lambda: reader_book(release_id, user.user_id))
        return book if user.is_admin else requester_book(book)

    @app.get("/api/reader/books/{release_id}/pages/{page_index}")
    async def read_page(release_id: str, page_index: int, request: Request):
        async with page_reads:
            # The open file descriptor pins the book: moving or deleting it
            # while a page is decompressed does not disturb the page.
            read, close, etag, media_type = await run_in_threadpool(
                read_settled,
                release_id,
                lambda: open_reader_page(release_id, page_index),
                lambda page: page[1](),
            )
            headers = {"Cache-Control": "private, max-age=86400", "ETag": etag}
            # Read once: the setting may change while this page waits.
            max_width = smaller.max_width
            key = smaller.key(release_id, page_index, etag, max_width)
            small_headers = {**headers, "ETag": f'"{key}"'}
            known = request.headers.get("if-none-match")
            try:
                if key and known == small_headers["ETag"]:
                    return Response(status_code=304, headers=small_headers)
                if key and (small := await run_in_threadpool(smaller.find, key)):
                    return Response(
                        small, media_type="image/webp", headers=small_headers
                    )
                if not key and known == etag:
                    return Response(status_code=304, headers=headers)
                try:
                    content = await run_in_threadpool(read)
                except (OSError, zipfile.BadZipFile) as exc:
                    raise HTTPException(
                        status_code=422, detail="The book cannot be read"
                    ) from exc
            finally:
                close()
        # Outside the read limit: a conversion must not hold up other pages.
        if key and (small := await smaller.convert(key, content, max_width)):
            return Response(small, media_type="image/webp", headers=small_headers)
        if known == etag:
            return Response(status_code=304, headers=headers)
        return Response(content, media_type=media_type, headers=headers)

    @app.put("/api/reader/series/{manga_id}/bookmark")
    def save_bookmark(manga_id: str, payload: dict[str, object], user: CurrentUser):
        return update_reader_bookmark(manga_id, payload, user.user_id)

    @app.put("/api/reader/series/{manga_id}/preference")
    def save_preference(manga_id: str, payload: ReaderPreference, user: CurrentUser):
        try:
            database.save_reader_preference(
                manga_id, user_id=user.user_id, **payload.model_dump()
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        return payload

    @app.delete("/api/reader/series/{manga_id}/bookmark")
    def delete_reader_bookmark(manga_id: str, user: CurrentUser):
        try:
            database.get_manga(manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        database.clear_reader_bookmark(manga_id, user_id=user.user_id)
        return Response(status_code=204)

    return BookAccess(
        release_and_pages, open_reader_page, read_settled, page_reads
    ), NativeReaderRoutes(
        read_book=read_book,
        read_page=read_page,
        list_bookmarks=list_bookmarks,
        save_bookmark=save_bookmark,
        delete_bookmark=delete_reader_bookmark,
    )
