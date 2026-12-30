"""Read-only libraries: adopt an existing collection in place.

An operator points Tankarr at a folder that already holds their books. Tankarr
scans it, shows what it found, and on an explicit mapping records each book as
owned by a series without copying, moving, renaming or repackaging anything.

Safety comes from the data model, not from care in every caller:

* An adopted book is a ``chapter_release`` row with provider ``adopted``,
  ``downloaded=1`` and no ``library_path``. Every managed-library operation
  (organize, delete, replace, recycle, reader sync) works from
  ``library_path`` or the managed naming scheme under the library root, so
  none of them can reach a file in a read-only library; the database refuses
  the deletion and replacement paths outright.
* The location lives in ``adopted_file`` and is only ever opened for reading
  here: directory listings, ``stat`` and archive indexes for the preview.
* A root must not overlap the managed library, the data folder or a download
  folder, the places where Tankarr does write and delete.
* A library folder may share its storage with a root when the operator asked
  for that. The same files then have a second, writable path;
  ``readonly_guard`` recognises them there by their storage.

A root that is not mounted leaves every record in place; its books are shown
as unavailable and still count as owned, so a missing mount never turns into a
backlog of downloads.

Numbered volumes and loose chapter files are both adopted. The built-in reader
streams ZIP/CBZ books and folders of pages straight from the root, read-only.
A scan or an adoption of a large root can run as a background job that reports
progress and can be cancelled; a cancelled adoption keeps what it recorded.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import stat
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from tankarr.archive import IMAGE_SUFFIXES, is_junk_name
from tankarr.chapter_mapping import canonical_number
from tankarr.config import Settings
from tankarr.database import ADOPTED_PROVIDER, Database, utc_now
from tankarr.epub import EPUB_SUFFIXES
from tankarr.importer import (
    ARCHIVE_SUFFIXES,
    PDF_SUFFIXES,
    RAR_SUFFIXES,
    SIDECAR_SUFFIXES,
    LibraryImporter,
    _pdf_page_count,
    _rar_image_count,
    _zip_image_count,
    direct_folder_book_images,
    ignored_subfolders,
    is_rar_file,
    looks_like_page_run,
    natural_key,
)
from tankarr.library_roots import LibraryRoots, same_storage
from tankarr.readonly_guard import Protection, ReadOnlyGuard
from tankarr.service import LocalImportConflict

# EPUBs require conversion to CBZ and are excluded from read-only libraries.
READONLY_ARCHIVE_SUFFIXES = frozenset(ARCHIVE_SUFFIXES - EPUB_SUFFIXES)

logger = logging.getLogger(__name__)

# Book formats the built-in reader streams from a read-only library.
READER_FORMATS = frozenset({"zip", "folder"})

# Finished background jobs kept for their result.
JOB_HISTORY = 20


class ReadOnlyLibraryError(ValueError):
    """A request about a read-only library that cannot be carried out."""


class ReadOnlyLibraryBusy(ReadOnlyLibraryError):
    """Another scan or adoption of the same root is still running."""


class ReadOnlyJobCancelled(Exception):
    """The operator cancelled a background scan or adoption."""


class AdoptedBookUnavailable(Exception):
    """An adopted book cannot be opened now; carries the HTTP status to report."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class JobProgress:
    """Progress and cancellation shared between a job and its worker thread."""

    def __init__(self) -> None:
        self.cancel_event = threading.Event()
        self.phase = "scanning"
        self.done = 0
        self.total: int | None = None

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def check(self) -> None:
        if self.cancel_event.is_set():
            raise ReadOnlyJobCancelled()

    def start(self, phase: str, total: int | None) -> None:
        self.phase, self.done, self.total = phase, 0, total

    def as_dict(self) -> dict[str, Any]:
        return {"phase": self.phase, "done": self.done, "total": self.total}


def adopted_chapter_id(root_id: str, relative_path: str) -> str:
    digest = hashlib.sha256(f"{root_id}\0{relative_path}".encode()).hexdigest()
    return f"adopted-{digest[:32]}"


def _normalized_title(value: object) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", str(value or "").casefold()).split())


def _within(path: Path, other: Path) -> bool:
    return path == other or other in path.parents


class ReadOnlyLibraries:
    def __init__(self, settings: Settings, database: Database, service: Any):
        self.settings = settings
        self.database = database
        self.service = service
        # Set by the application: adds a catalogue work as a series, unmonitored.
        self.catalogue_series: (
            Callable[[str, str], Awaitable[dict[str, Any]]] | None
        ) = None
        self._jobs: dict[str, dict[str, Any]] = {}
        self._job_progress: dict[str, JobProgress] = {}
        self._job_tasks: dict[str, asyncio.Task] = {}

    # ------------------------------- roots ---------------------------------

    def get_root(self, root_id: str) -> dict[str, Any]:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM readonly_library_root WHERE id=?", (root_id,)
            ).fetchone()
        if row is None:
            raise KeyError(root_id)
        return dict(row)

    @staticmethod
    def _root_available(path: Path) -> bool:
        try:
            return path.is_dir() and not path.is_symlink()
        except OSError:
            return False

    def list_roots(self) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            roots = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM readonly_library_root ORDER BY lower(label), path"
                )
            ]
            counts = {
                str(row["root_id"]): int(row["count"])
                for row in connection.execute(
                    "SELECT root_id, COUNT(*) AS count FROM adopted_file GROUP BY root_id"
                )
            }
        result = []
        for root in roots:
            path = Path(root["path"])
            available = self._root_available(path)
            result.append(
                {
                    **root,
                    "available": available,
                    # Informational only: Tankarr never writes here either way.
                    "writable": available and os.access(path, os.W_OK),
                    "volumes": counts.get(str(root["id"]), 0),
                }
            )
        return result

    def _forbidden_roots(self) -> list[tuple[str, Path]]:
        candidates: list[tuple[str, Path | None]] = [
            ("the managed library", self.settings.library_dir),
            *(
                (f"the library folder {root.label}", root.path)
                for root in LibraryRoots(self.settings, self.database).additional()
            ),
            ("the data folder", self.settings.data_dir),
            ("the torrent download folder", self.settings.torrent_download_dir),
            ("the Usenet download folder", self.settings.usenet_download_dir),
        ]
        resolved: list[tuple[str, Path]] = []
        for label, path in candidates:
            if path is None:
                continue
            try:
                resolved.append((label, Path(path).resolve()))
            except OSError:
                continue
        return resolved

    def add_root(self, raw_path: str, label: str = "") -> dict[str, Any]:
        self.service.assert_mutations_allowed(db_only=True)
        text = str(raw_path or "").strip()
        if not text:
            raise ReadOnlyLibraryError("Enter the folder of the existing library")
        path = Path(text)
        if not path.is_absolute():
            raise ReadOnlyLibraryError("The folder must be an absolute path")
        if path.is_symlink():
            raise ReadOnlyLibraryError("The folder must not be a symbolic link")
        if not path.is_dir():
            raise ReadOnlyLibraryError(f"Folder not found: {path}")
        resolved = path.resolve()
        if resolved == Path(resolved.anchor):
            raise ReadOnlyLibraryError("The root of the file system cannot be adopted")
        folders = {
            root.path
            for root in LibraryRoots(self.settings, self.database).additional()
        }
        for name, forbidden in self._forbidden_roots():
            if (
                _within(resolved, forbidden)
                or _within(forbidden, resolved)
                # The same storage under another path. Beside a library folder
                # that is allowed: readonly_guard protects the books there.
                or forbidden not in folders
                and (
                    same_storage(resolved, forbidden)
                    or same_storage(forbidden, resolved)
                )
            ):
                raise ReadOnlyLibraryError(
                    f"A read-only library cannot overlap {name} ({forbidden}), "
                    "where Tankarr writes and deletes files"
                )
        for existing in self.list_roots():
            other = Path(existing["path"])
            if _within(resolved, other) or _within(other, resolved):
                raise ReadOnlyLibraryError(
                    f"This folder overlaps the read-only library {other}"
                )
        root = {
            "id": secrets.token_hex(8),
            "path": str(resolved),
            "label": " ".join(str(label or "").split())[:120] or resolved.name,
            "created_at": utc_now(),
        }
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO readonly_library_root (id, path, label, created_at) "
                "VALUES (:id, :path, :label, :created_at)",
                root,
            )
        ReadOnlyGuard(self.database).remember_root(root["id"], resolved)
        return next(item for item in self.list_roots() if item["id"] == root["id"])

    def remove_root(self, root_id: str) -> dict[str, Any]:
        """Forget a root and the books adopted from it. Its files are not touched."""

        self.service.assert_mutations_allowed(db_only=True)
        self.get_root(root_id)
        folder = Protection(self.database).sole_guard(
            root_id,
            [
                self.settings.library_dir,
                *(
                    root.path
                    for root in LibraryRoots(self.settings, self.database).additional()
                ),
            ],
        )
        if folder is not None:
            raise ReadOnlyLibraryError(
                f"The library folder {folder} shares its files with this read-only "
                "library. Without it, Tankarr would take them for untracked files "
                "and could recycle them. Remove that library folder first"
            )
        with self.database.connect() as connection:
            forgotten = connection.execute(
                "DELETE FROM chapter_release WHERE provider=? AND id IN "
                "(SELECT chapter_id FROM adopted_file WHERE root_id=?)",
                (ADOPTED_PROVIDER, root_id),
            ).rowcount
            connection.execute("DELETE FROM adopted_file WHERE root_id=?", (root_id,))
            connection.execute(
                "DELETE FROM readonly_library_root WHERE id=?", (root_id,)
            )
        return {"removed": root_id, "volumes_forgotten": int(forgotten)}

    # ------------------------------ scanning --------------------------------

    def _walk(
        self,
        directory: Path,
        root: Path,
        items: list[dict[str, Any]],
        unsupported: list[dict[str, str]],
        progress: JobProgress | None = None,
    ) -> None:
        try:
            children = sorted(directory.iterdir(), key=lambda p: natural_key(p.name))
        except OSError as exc:
            unsupported.append(
                {
                    "path": directory.relative_to(root).as_posix() or ".",
                    "reason": f"Folder cannot be read: {exc.strerror or exc}",
                }
            )
            return
        loose_images: list[Path] = []
        holds_archives = False
        for child in children:
            if progress is not None:
                progress.check()
                progress.done += 1
            if is_junk_name(child.name):
                continue
            relative = child.relative_to(root).as_posix()
            if child.is_symlink():
                unsupported.append(
                    {"path": relative, "reason": "Symbolic links are not followed"}
                )
                continue
            if child.is_dir():
                direct_images = direct_folder_book_images(child)
                if direct_images:
                    item = LibraryImporter._folder_item(
                        child, relative, len(direct_images)
                    )
                    item["format"] = "folder"
                    items.append(item)
                    unsupported.extend(
                        {
                            "path": folder.relative_to(root).as_posix(),
                            "reason": "Folder inside a book; its files are not adopted",
                        }
                        for folder in ignored_subfolders(child)
                    )
                else:
                    self._walk(child, root, items, unsupported, progress)
                continue
            if not child.is_file():
                unsupported.append({"path": relative, "reason": "Not a regular file"})
                continue
            suffix = child.suffix.lower()
            if suffix in IMAGE_SUFFIXES:
                loose_images.append(child)
                continue
            holds_archives = holds_archives or suffix in ARCHIVE_SUFFIXES
            if suffix not in READONLY_ARCHIVE_SUFFIXES:
                if suffix not in SIDECAR_SUFFIXES:
                    unsupported.append(
                        {
                            "path": relative,
                            "reason": f"Unsupported format: {suffix or 'no extension'}",
                        }
                    )
                continue
            if suffix in PDF_SUFFIXES:
                images = _pdf_page_count(child)
                if images == -1:
                    unsupported.append(
                        {
                            "path": relative,
                            "reason": "Reading PDFs requires the pdfinfo tool",
                        }
                    )
                    continue
                file_format = "pdf"
            elif suffix in RAR_SUFFIXES or is_rar_file(child):
                images = _rar_image_count(child)
                if images == -1:
                    unsupported.append(
                        {
                            "path": relative,
                            "reason": "Reading RAR archives requires bsdtar, unar, unrar or 7-Zip",
                        }
                    )
                    continue
                file_format = "rar"
            else:
                images = _zip_image_count(child)
                file_format = "zip"
            if images <= 0:
                unsupported.append(
                    {"path": relative, "reason": "No pages found in this file"}
                )
                continue
            item = LibraryImporter._archive_item(child, relative, images)
            item["format"] = file_format
            items.append(item)
        # Covers and artwork are expected here; a run of pages is not.
        if not holds_archives and looks_like_page_run(loose_images):
            unsupported.append(
                {
                    "path": directory.relative_to(root).as_posix(),
                    "reason": (
                        f"Loose pages not adopted: {len(loose_images)}. Pages need "
                        "a folder of their own with no other books"
                    ),
                }
            )

    def _adopted_rows(self, root_id: str) -> dict[str, dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT a.*, c.manga_id, c.volume, c.chapter, c.release_unit,
                       c.language
                FROM adopted_file a
                JOIN chapter_release c ON c.id = a.chapter_id
                WHERE a.root_id=?
                """,
                (root_id,),
            ).fetchall()
        return {str(row["relative_path"]): dict(row) for row in rows}

    def _series_index(self) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id, title, metadata_title, title_override, preferred_language "
                "FROM manga"
            ).fetchall()
        series = []
        for row in rows:
            names = {
                _normalized_title(row[key])
                for key in ("title", "metadata_title", "title_override")
                if row[key]
            }
            series.append(
                {
                    "id": str(row["id"]),
                    "title": str(
                        row["title_override"] or row["metadata_title"] or row["title"]
                    ),
                    "language": str(row["preferred_language"] or ""),
                    "names": names,
                }
            )
        return series

    def _owned_units(
        self, manga_id: str, *, exclude_ids: set[str] = frozenset()
    ) -> dict[tuple[str, str], str]:
        """Volumes and chapters a series owns in its language, with the owner."""

        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT c.id, c.volume, c.chapter, c.canonical_chapter, c.release_unit
                FROM chapter_release c
                JOIN manga m ON m.id = c.manga_id
                WHERE c.manga_id=? AND c.downloaded=1
                  AND c.language = m.preferred_language
                """,
                (manga_id,),
            ).fetchall()
        owned: dict[tuple[str, str], str] = {}
        for row in rows:
            if str(row["id"]) in exclude_ids:
                continue
            chapter = (
                None
                if str(row["release_unit"] or "chapter") == "volume"
                else canonical_number(row["canonical_chapter"] or row["chapter"])
            )
            volume = canonical_number(row["volume"])
            if chapter is not None:
                owned.setdefault(("chapter", chapter), str(row["id"]))
            elif volume is not None:
                owned.setdefault(("volume", volume), str(row["id"]))
        return owned

    @staticmethod
    def _changed(record: dict[str, Any], current: os.stat_result) -> bool:
        return (
            int(record["size"]) != _entry_size(current)
            or int(record["mtime_ns"]) != current.st_mtime_ns
            or (
                record.get("inode") is not None
                and int(record["inode"]) != current.st_ino
            )
        )

    def _scan_groups(
        self, root: Path, progress: JobProgress | None = None
    ) -> tuple[list[dict[str, Any]], list[dict]]:
        items: list[dict[str, Any]] = []
        unsupported: list[dict[str, str]] = []
        if progress is not None:
            progress.start("scanning", None)
        self._walk(root, root, items, unsupported, progress)
        formats = {item["path"]: item.pop("format") for item in items}
        groups = LibraryImporter._group_items(items, root=root)
        for group in groups:
            for item in group["items"]:
                item["format"] = formats[item["path"]]
        return groups, unsupported

    def _resolved_root(self, root_id: str) -> tuple[dict[str, Any], Path]:
        record = self.get_root(root_id)
        root = Path(record["path"])
        if not self._root_available(root):
            raise FileNotFoundError(
                f"The read-only library {record['label']} is not available at "
                f"{root}; its books stay recorded and are shown as unavailable"
            )
        return record, root

    def _classify(
        self,
        root: Path,
        group: dict[str, Any],
        adopted: dict[str, dict[str, Any]],
        target_id: str | None,
    ) -> dict[str, Any]:
        """Sort one group's files into books, duplicates and unresolved files.

        A book is a numbered volume or a loose chapter file. Each is keyed by
        its unit and number, so a chapter never stands in for a volume.
        """

        books: list[dict[str, Any]] = []
        unresolved: list[dict[str, str]] = []
        for item in group["items"]:
            chapter = canonical_number(item.get("chapter"))
            volume = canonical_number(item.get("volume"))
            if chapter is not None:
                books.append(
                    {**item, "unit": "chapter", "chapter": chapter, "volume": volume}
                )
            elif volume is not None:
                books.append({**item, "unit": "volume", "volume": volume})
            else:
                unresolved.append(
                    {
                        "path": item["path"],
                        "reason": "No volume or chapter number could be read from the name",
                    }
                )
        by_unit: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for book in books:
            by_unit.setdefault(_unit_key(book), []).append(book)
        own_ids = {
            adopted[book["path"]]["chapter_id"]
            for book in books
            if book["path"] in adopted
        }
        owned = self._owned_units(target_id, exclude_ids=own_ids) if target_id else {}
        paths = {row["chapter_id"]: path for path, row in adopted.items()}
        duplicates: list[dict[str, Any]] = []
        for (unit, number), members in by_unit.items():
            if len(members) > 1:
                duplicates.append(
                    {
                        unit: number,
                        "paths": [member["path"] for member in members],
                        "reason": f"Several files claim this {unit}; none is adopted until one remains",
                    }
                )
        duplicate_units = {key for key, members in by_unit.items() if len(members) > 1}
        for book in books:
            record = adopted.get(book["path"])
            if record is not None:
                try:
                    current = (root / book["path"]).stat()
                except OSError:
                    current = None
                if target_id and str(record["manga_id"]) != target_id:
                    book["status"] = "conflict"
                    book["reason"] = "Already adopted by another series"
                elif current is not None and self._changed(record, current):
                    book["status"] = "changed"
                else:
                    book["status"] = "registered"
                book["manga_id"] = str(record["manga_id"])
            elif _unit_key(book) in duplicate_units:
                book["status"] = "duplicate"
            elif _unit_key(book) in owned:
                previous = paths.get(owned[_unit_key(book)])
                if previous is not None and _file_missing(root / previous):
                    # The adopted file was renamed or replaced: follow it.
                    book["status"] = "changed"
                    book["reason"] = f"Moved from {previous}"
                    book["moved_from"] = previous
                    book["manga_id"] = str(adopted[previous]["manga_id"])
                else:
                    book["status"] = "owned"
                    book["reason"] = f"The series already owns this {book['unit']}"
            else:
                book["status"] = "new"
        books.sort(
            key=lambda book: (
                0 if book["unit"] == "volume" else 1,
                _number_key(_unit_key(book)[1]),
                natural_key(book["path"]),
            )
        )
        return {"books": books, "duplicates": duplicates, "unresolved": unresolved}

    def scan(self, root_id: str, progress: JobProgress | None = None) -> dict[str, Any]:
        """Preview what adopting this root would register. Nothing is written."""

        record, root = self._resolved_root(root_id)
        groups, unsupported = self._scan_groups(root, progress)
        adopted = self._adopted_rows(root_id)
        series = self._series_index()
        titles = {item["id"]: item["title"] for item in series}
        seen: set[str] = set()
        preview_groups = []
        if progress is not None:
            progress.start("classifying", len(groups))
        for group in groups:
            if progress is not None:
                progress.check()
                progress.done += 1
            seen.update(item["path"] for item in group["items"])
            registered = sorted(
                {
                    str(adopted[item["path"]]["manga_id"])
                    for item in group["items"]
                    if item["path"] in adopted
                }
            )
            wanted_name = _normalized_title(group["title"])
            candidates = [
                {"id": item["id"], "title": item["title"], "language": item["language"]}
                for item in series
                if wanted_name and wanted_name in item["names"]
            ]
            if len(registered) == 1:
                mapping, suggested = "registered", registered[0]
            elif len(registered) > 1:
                mapping, suggested = "ambiguous", None
            elif len(candidates) == 1:
                mapping, suggested = "matched", candidates[0]["id"]
            elif candidates:
                mapping, suggested = "ambiguous", None
            else:
                mapping, suggested = "new", None
            classified = self._classify(root, group, adopted, suggested)
            preview_groups.append(
                {
                    "key": group["key"],
                    "title": group["title"],
                    "authors": group["authors"],
                    "mapping": mapping,
                    "suggested_manga_id": suggested,
                    "suggested_title": titles.get(suggested or ""),
                    "candidates": candidates,
                    **classified,
                }
            )
        seen.update(
            book["moved_from"]
            for group in preview_groups
            for book in group["books"]
            if "moved_from" in book
        )
        missing = [
            {
                "path": path,
                "manga_id": str(item["manga_id"]),
                "title": titles.get(str(item["manga_id"]), ""),
                "volume": item["volume"],
                "chapter": item["chapter"]
                if str(item["release_unit"] or "") == "chapter"
                else None,
            }
            for path, item in sorted(adopted.items())
            if path not in seen
        ]
        books = [book for group in preview_groups for book in group["books"]]
        return {
            "root": next(
                item for item in self.list_roots() if item["id"] == record["id"]
            ),
            "groups": preview_groups,
            "unsupported": unsupported,
            "missing": missing,
            "summary": {
                "series": len(preview_groups),
                "volumes": sum(1 for book in books if book["unit"] == "volume"),
                "chapters": sum(1 for book in books if book["unit"] == "chapter"),
                "new": sum(1 for book in books if book["status"] == "new"),
                "registered": sum(
                    1 for book in books if book["status"] == "registered"
                ),
                "duplicates": sum(
                    1 for book in books if book["status"] in {"duplicate", "owned"}
                ),
                "unresolved": sum(len(group["unresolved"]) for group in preview_groups),
                "ambiguous": sum(
                    1 for group in preview_groups if group["mapping"] == "ambiguous"
                ),
                "unsupported": len(unsupported),
                "missing": len(missing),
            },
        }

    # ------------------------------ adoption --------------------------------

    async def adopt(
        self,
        root_id: str,
        requests: list[dict[str, Any]],
        *,
        monitor: bool = False,
        progress: JobProgress | None = None,
    ) -> dict[str, Any]:
        """Register the chosen groups. Reads the root; never writes to it.

        Each group names its series explicitly: an existing one, a new local
        series, or a catalogue work added as a new series. Duplicates and
        unresolved files are reported, never chosen for the operator. New
        series are created unmonitored and adoption starts no search, grab or
        download. ``monitor`` opts in: a target series that is not monitored
        is switched to monitor all its books, so the next monitor pass looks
        for the ones missing from both libraries.
        """

        self.service.assert_mutations_allowed(db_only=True)
        if not requests:
            raise ReadOnlyLibraryError("Choose at least one series to adopt")
        record, root = self._resolved_root(root_id)
        groups, _unsupported = await asyncio.to_thread(
            self._scan_groups, root, progress
        )
        by_key = {group["key"]: group for group in groups}
        result: dict[str, Any] = {
            "registered": 0,
            "updated": 0,
            "unchanged": 0,
            "series": [],
            "duplicates": [],
            "unresolved": [],
            "conflicts": [],
            "errors": [],
            "cancelled": False,
        }
        if progress is not None:
            progress.start("adopting", len(requests))
        for request in requests:
            if progress is not None:
                if progress.cancelled:
                    result["cancelled"] = True
                    break
                progress.done += 1
            key = str(request.get("key") or "")
            group = by_key.get(key)
            if group is None:
                result["errors"].append(
                    {
                        "group": key,
                        "error": "This group is no longer in the folder; scan again",
                    }
                )
                continue
            try:
                manga = await self._target_series(group, request)
            except (KeyError, LocalImportConflict, ValueError) as exc:
                message = "Series not found" if isinstance(exc, KeyError) else str(exc)
                result["errors"].append({"group": group["title"], "error": message})
                continue
            try:
                async with self.service._mutation_lock:
                    outcome = await asyncio.to_thread(
                        self._register_group, record["id"], root, group, manga, progress
                    )
            except OSError as exc:
                # A file renamed or a share gone since the scan: report this
                # series and go on with the others.
                result["errors"].append(
                    {"group": group["title"], "error": f"{type(exc).__name__}: {exc}"}
                )
                continue
            for name in ("registered", "updated", "unchanged"):
                result[name] += outcome[name]
            for name in ("duplicates", "unresolved", "conflicts"):
                result[name].extend(outcome[name])
            manga_id = str(manga["id"])
            mode = str(self.database.get_manga(manga_id).get("monitor_mode") or "none")
            if monitor and mode == "none":
                await asyncio.to_thread(
                    self.database.configure_monitor_mode, manga_id, "all"
                )
                mode = "all"
            result["series"].append(
                {
                    "manga_id": manga_id,
                    "title": str(manga["title"]),
                    "registered": outcome["registered"],
                    "monitored": mode != "none",
                }
            )
            if outcome["cancelled"]:
                result["cancelled"] = True
                break
        return result

    async def _target_series(
        self, group: dict[str, Any], request: dict[str, Any]
    ) -> dict[str, Any]:
        target_id = str(request.get("target_manga_id") or "").strip()
        new_series = request.get("new_series")
        catalogue = request.get("catalogue")
        if sum(1 for choice in (target_id, new_series, catalogue) if choice) != 1:
            raise ReadOnlyLibraryError(
                "Choose an existing series, a catalogue work or a new local "
                f"series for {group['title']}"
            )
        if target_id:
            return self.database.get_manga(target_id)
        if catalogue:
            catalogue_id = str(catalogue.get("id") or "").strip()
            language = str(catalogue.get("language") or "").strip()
            if not catalogue_id:
                raise ReadOnlyLibraryError("Choose a catalogue work")
            if not language:
                raise ReadOnlyLibraryError("Choose the language of the new series")
            if self.catalogue_series is None:
                raise ReadOnlyLibraryError("The catalogue is not available")
            # Created unmonitored, like a new local series; the monitor
            # switch of the adoption decides afterwards.
            return await self.catalogue_series(catalogue_id, language)
        title = " ".join(str(new_series.get("title") or group["title"]).split())
        language = str(new_series.get("language") or "").strip()
        if not title:
            raise ReadOnlyLibraryError("A series title is required")
        if not language:
            raise ReadOnlyLibraryError("Choose the language of the new series")
        authors = [
            " ".join(str(author).split())
            for author in new_series.get("authors") or group.get("authors") or []
            if str(author).strip()
        ]
        manga = {
            "id": LibraryImporter._deterministic_manga_id(title, authors),
            "provider": "local",
            "title": title,
            "description": "",
            "cover_url": None,
            "authors": authors,
            "original_language": None,
            "status": None,
            "year": None,
            "last_volume": None,
            "last_chapter": None,
            "available_languages": [language],
            "source_url": None,
        }
        # A new local series has no download source and monitor mode "none":
        # nothing is searched for it until the operator links a source and
        # turns monitoring on.
        return await self.service.register_local_import_series(manga, language)

    def _register_group(
        self,
        root_id: str,
        root: Path,
        group: dict[str, Any],
        manga: dict[str, Any],
        progress: JobProgress | None = None,
    ) -> dict[str, Any]:
        manga_id = str(manga["id"])
        language = str(manga.get("preferred_language") or "en")
        adopted = self._adopted_rows(root_id)
        classified = self._classify(root, group, adopted, manga_id)
        outcome: dict[str, Any] = {
            "registered": 0,
            "updated": 0,
            "unchanged": 0,
            "duplicates": [
                {**entry, "series": manga["title"]}
                for entry in classified["duplicates"]
            ],
            "unresolved": classified["unresolved"],
            "conflicts": [],
            "cancelled": False,
        }
        now = utc_now()
        for book in classified["books"]:
            if progress is not None and progress.cancelled:
                # Every book is its own transaction: what is recorded stays
                # recorded, and adopting again picks up the rest.
                outcome["cancelled"] = True
                break
            status = book["status"]
            unit, number = _unit_key(book)
            if status == "duplicate":
                continue
            if status == "owned":
                outcome["duplicates"].append(
                    {
                        unit: number,
                        "paths": [book["path"]],
                        "series": manga["title"],
                        "reason": book["reason"],
                    }
                )
                continue
            if status == "conflict":
                outcome["conflicts"].append(
                    {"path": book["path"], "reason": book["reason"]}
                )
                continue
            if status == "registered":
                outcome["unchanged"] += 1
                continue
            path = self._confined(root, book["path"])
            current = path.stat()
            entry = {
                "size": _entry_size(current),
                "mtime_ns": current.st_mtime_ns,
                "inode": current.st_ino or None,
            }
            with self.database.connect() as connection:
                if status == "changed":
                    # The record keeps its ID, and so its bookmarks, on a move.
                    record = adopted[book.get("moved_from") or book["path"]]
                    chapter_id = str(record["chapter_id"])
                    connection.execute(
                        """
                        UPDATE adopted_file
                        SET relative_path=?, kind=?, format=?, size=?, mtime_ns=?,
                            inode=?, checked_at=?
                        WHERE chapter_id=?
                        """,
                        (
                            book["path"],
                            book["kind"],
                            book["format"],
                            entry["size"],
                            entry["mtime_ns"],
                            entry["inode"],
                            now,
                            chapter_id,
                        ),
                    )
                    connection.execute(
                        "UPDATE chapter_release SET pages=?, updated_at=? WHERE id=?",
                        (book.get("images"), now, chapter_id),
                    )
                    outcome["updated"] += 1
                    continue
                chapter_id = adopted_chapter_id(root_id, book["path"])
                if connection.execute(
                    "SELECT 1 FROM chapter_release WHERE id=?", (chapter_id,)
                ).fetchone():
                    # A book adopted at this path has moved and kept its ID.
                    chapter_id = adopted_chapter_id(root_id, f"{book['path']}\0{now}")
                chapter = number if unit == "chapter" else None
                connection.execute(
                    """
                    INSERT INTO chapter_release (
                        id, manga_id, volume, chapter, source_chapter,
                        canonical_chapter, numbering_status, numbering_method,
                        numbering_confidence, numbering_evidence_json,
                        numbering_version, title, language, provider,
                        release_unit, groups_json, publish_at, source_url,
                        pages, version, downloaded, library_path,
                        library_sha256, local_import_sha256, first_seen_at,
                        updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'mapped', 'adopted',
                              1.0, '{}', 1, ?, ?, ?, ?, '[]', NULL, '',
                              ?, 1, 1, NULL, NULL, NULL, ?, ?)
                    """,
                    (
                        chapter_id,
                        manga_id,
                        book.get("volume"),
                        chapter,
                        chapter,
                        chapter,
                        f"{unit.capitalize()} {number}",
                        language,
                        ADOPTED_PROVIDER,
                        unit,
                        book.get("images"),
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO adopted_file (
                        chapter_id, root_id, relative_path, kind, format, size,
                        mtime_ns, inode, adopted_at, checked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chapter_id,
                        root_id,
                        book["path"],
                        book["kind"],
                        book["format"],
                        entry["size"],
                        entry["mtime_ns"],
                        entry["inode"],
                        now,
                        now,
                    ),
                )
            outcome["registered"] += 1
        return outcome

    @staticmethod
    def _confined(root: Path, relative: str) -> Path:
        path = root / relative
        resolved = path.resolve()
        if not _within(resolved, root.resolve()) or resolved == root.resolve():
            raise ReadOnlyLibraryError(
                f"Path escapes the read-only library: {relative}"
            )
        current = root
        for part in Path(relative).parts:
            current /= part
            if current.is_symlink():
                raise ReadOnlyLibraryError(f"Symbolic link in path: {relative}")
        return path

    # ------------------------------ inventory -------------------------------

    def volumes(
        self, *, root_id: str | None = None, manga_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Adopted books with their location and whether they can be read now."""

        clauses, parameters = [], []
        if root_id is not None:
            clauses.append("a.root_id=?")
            parameters.append(root_id)
        if manga_id is not None:
            clauses.append("c.manga_id=?")
            parameters.append(manga_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.database.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT a.*, c.manga_id, c.volume, c.chapter, c.release_unit,
                       c.language, c.pages, r.path AS root_path, r.label AS root_label,
                       COALESCE(NULLIF(trim(m.title_override), ''),
                                NULLIF(trim(m.metadata_title), ''),
                                m.title) AS series_title
                FROM adopted_file a
                JOIN chapter_release c ON c.id = a.chapter_id
                JOIN readonly_library_root r ON r.id = a.root_id
                JOIN manga m ON m.id = c.manga_id
                {where}
                """,
                parameters,
            ).fetchall()
        root_state: dict[str, bool] = {}
        result = []
        for row in rows:
            record = dict(row)
            root = Path(record.pop("root_path"))
            key = str(record["root_id"])
            if key not in root_state:
                root_state[key] = self._root_available(root)
            path = root / str(record["relative_path"])
            if not root_state[key]:
                state = "root_unavailable"
            else:
                try:
                    current = path.lstat()
                except OSError:
                    state = "missing"
                else:
                    if stat.S_ISLNK(current.st_mode):
                        state = "missing"
                    elif self._changed(record, current):
                        state = "changed"
                    else:
                        state = "available"
            unit = "chapter" if record.pop("release_unit") == "chapter" else "volume"
            record.update(
                {
                    "unit": unit,
                    "path": str(path),
                    "state": state,
                    "available": state in {"available", "changed"},
                    "readable": str(record["format"]) in READER_FORMATS,
                }
            )
            result.append(record)
        result.sort(
            key=lambda item: (
                str(item["series_title"]).casefold(),
                0 if item["unit"] == "volume" else 1,
                _number_key(
                    item["chapter"] if item["unit"] == "chapter" else item["volume"]
                ),
                str(item["relative_path"]),
            )
        )
        return result

    # --------------------------- background jobs ----------------------------

    async def start_job(
        self,
        root_id: str,
        kind: str,
        *,
        groups: list[dict[str, Any]] | None = None,
        monitor: bool = False,
    ) -> dict[str, Any]:
        """Run a scan or an adoption outside the request, with progress.

        A root has at most one job at a time. Errors that make the job
        pointless (unknown or unmounted root, empty choice) are raised here,
        before anything starts.
        """

        if kind not in {"scan", "adopt"}:
            raise ReadOnlyLibraryError(f"Unknown job: {kind}")
        self._resolved_root(root_id)
        if kind == "adopt":
            self.service.assert_mutations_allowed(db_only=True)
            if not groups:
                raise ReadOnlyLibraryError("Choose at least one series to adopt")
        for job in self._jobs.values():
            if job["root_id"] == root_id and job["state"] == "running":
                raise ReadOnlyLibraryBusy(
                    "A scan or adoption of this library is already running"
                )
        progress = JobProgress()
        job_id = secrets.token_hex(8)
        self._jobs[job_id] = {
            "id": job_id,
            "kind": kind,
            "root_id": root_id,
            "state": "running",
            "result": None,
            "error": None,
            "started_at": utc_now(),
            "finished_at": None,
        }
        self._job_progress[job_id] = progress
        self._job_tasks[job_id] = asyncio.create_task(
            self._run_job(job_id, kind, root_id, progress, groups or [], monitor),
            name=f"tankarr-readonly-{kind}-{job_id}",
        )
        self._forget_finished_jobs()
        return self.job(job_id)

    async def _run_job(
        self,
        job_id: str,
        kind: str,
        root_id: str,
        progress: JobProgress,
        groups: list[dict[str, Any]],
        monitor: bool,
    ) -> None:
        job = self._jobs[job_id]
        try:
            if kind == "scan":
                result = await asyncio.to_thread(self.scan, root_id, progress)
            else:
                result = await self.adopt(
                    root_id, groups, monitor=monitor, progress=progress
                )
        except ReadOnlyJobCancelled:
            job["state"] = "cancelled"
        except KeyError:
            job.update(state="failed", error="Read-only library not found")
        except Exception as exc:  # noqa: BLE001 - reported on the job
            job.update(state="failed", error=str(exc) or type(exc).__name__)
        else:
            job["result"] = result
            job["state"] = "cancelled" if result.get("cancelled") else "completed"
        finally:
            job["finished_at"] = utc_now()
            self._job_tasks.pop(job_id, None)

    def _forget_finished_jobs(self) -> None:
        finished = [
            job_id for job_id, job in self._jobs.items() if job["state"] != "running"
        ]
        for job_id in finished[: max(0, len(finished) - JOB_HISTORY)]:
            self._jobs.pop(job_id, None)
            self._job_progress.pop(job_id, None)

    def job(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return {**job, "progress": self._job_progress[job_id].as_dict()}

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        """Ask a job to stop at the next file or book. Nothing is rolled back."""

        if job_id not in self._jobs:
            raise KeyError(job_id)
        self._job_progress[job_id].cancel_event.set()
        return self.job(job_id)

    async def wait_job(self, job_id: str, timeout: float) -> dict[str, Any]:
        """The job, once finished or after ``timeout`` seconds, whichever is first."""

        task = self._job_tasks.get(job_id)
        if task is not None and timeout > 0:
            await asyncio.wait({task}, timeout=timeout)
        return self.job(job_id)

    async def stop(self) -> None:
        for progress in self._job_progress.values():
            progress.cancel_event.set()
        tasks = list(self._job_tasks.values())
        if tasks:
            await asyncio.wait(tasks, timeout=5)


def _unit_key(book: dict[str, Any]) -> tuple[str, str]:
    unit = str(book.get("unit") or "volume")
    return unit, str(book["chapter"] if unit == "chapter" else book["volume"])


def _number_key(value: object) -> tuple[int, float, str]:
    try:
        return (0, float(str(value)), "")
    except (TypeError, ValueError):
        return (1, 0.0, str(value or ""))


def _file_missing(path: Path) -> bool:
    """Whether nothing Tankarr would read is left at this path."""

    try:
        return stat.S_ISLNK(path.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False


def _entry_size(current: os.stat_result) -> int:
    """The size recorded for a book; a folder of pages records zero."""

    return 0 if stat.S_ISDIR(current.st_mode) else int(current.st_size)


def adopted_book_location_with_root(
    database: Database, chapter_id: str
) -> tuple[Path, Path, str]:
    """Resolve an adopted book to ``(path, root, format)`` strictly read-only.

    The book is opened from its original path, confined to its root with no
    symbolic link on the way. A root that is not mounted, a missing file and a
    format the reader does not stream are reported as ``AdoptedBookUnavailable``.
    """

    with database.connect() as connection:
        row = connection.execute(
            """
            SELECT a.relative_path, a.format, r.path AS root_path, r.label
            FROM adopted_file a
            JOIN readonly_library_root r ON r.id = a.root_id
            WHERE a.chapter_id=?
            """,
            (chapter_id,),
        ).fetchone()
    if row is None:
        raise AdoptedBookUnavailable(404, "This book is not in a read-only library")
    file_format = str(row["format"])
    root = Path(str(row["root_path"]))
    if not ReadOnlyLibraries._root_available(root):
        raise AdoptedBookUnavailable(
            503,
            f"The read-only library {row['label']} is not available; "
            "mount it again to read this book",
        )
    if file_format not in READER_FORMATS:
        raise AdoptedBookUnavailable(
            415,
            "The built-in reader opens CBZ/ZIP books and folders of pages; "
            f"this book is a {file_format.upper()} file",
        )
    try:
        resolved_root = root.resolve(strict=True)
        path = ReadOnlyLibraries._confined(resolved_root, str(row["relative_path"]))
    except (OSError, ReadOnlyLibraryError) as exc:
        # The reason names the path, which a requester must not see.
        logger.warning("Adopted book %s refused: %s", chapter_id, exc)
        raise AdoptedBookUnavailable(
            403, "This book cannot be opened safely in its read-only library"
        ) from exc
    try:
        info = path.lstat()
    except OSError:
        info = None
    expected = stat.S_ISDIR if file_format == "folder" else stat.S_ISREG
    if info is None or not expected(info.st_mode):
        raise AdoptedBookUnavailable(
            404, "The adopted file is missing from its read-only library"
        )
    return path, resolved_root, file_format


def adopted_book_location(database: Database, chapter_id: str) -> tuple[Path, str]:
    """Where an adopted book can be read now, or why it cannot."""

    path, _root, file_format = adopted_book_location_with_root(database, chapter_id)
    return path, file_format


def readable_adopted_releases(
    database: Database, manga_ids: list[str]
) -> list[dict[str, Any]]:
    """Adopted books of these series in a format the built-in reader streams."""

    selected = list(dict.fromkeys(str(item) for item in manga_ids))
    if not selected:
        return []
    placeholders = ",".join("?" for _ in selected)
    formats = ",".join("?" for _ in READER_FORMATS)
    with database.connect() as connection:
        rows = connection.execute(
            f"""
            SELECT c.* FROM chapter_release c
            JOIN adopted_file a ON a.chapter_id = c.id
            WHERE c.provider=? AND c.downloaded=1
              AND c.manga_id IN ({placeholders}) AND a.format IN ({formats})
            """,
            (ADOPTED_PROVIDER, *selected, *sorted(READER_FORMATS)),
        ).fetchall()
    return [database._decode_chapter(row) for row in rows]
