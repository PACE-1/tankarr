"""Additional library folders: one folder per series, next to the main library.

The folder in ``TANKARR_LIBRARY_DIR`` stays the main library. An operator may
add more, for example one for comics on another disk. ``manga.library_root_id``
names the folder of a series; NULL is the main library, so an installation
without additional folders behaves as if this module did not exist.

The main library is *unused* once the additional folders take every kind of
series and no series is left in it. No reader library is needed for it then.

Safety rules:

* A folder carries the same identity marker as the main library. Without the
  recorded marker (a mount that is gone, another disk) the folder is
  *unavailable*: every operation on its series is refused with
  ``LibraryRootUnavailable`` and nothing about them is changed.
* Folders never overlap each other, the data folder, a download folder or a
  recycle folder.
* A folder may share its storage with a read-only library, but only when the
  operator says so. ``readonly_guard`` then keeps the files that were there
  before Tankarr out of every deletion, rename and cleanup.
* A folder that still holds series cannot be removed.

Each folder has its own recycle bin, because a retired file is renamed inside
the folder it lives in.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tankarr.archive import fsync_directory
from tankarr.config import Settings
from tankarr.database import Database, utc_now
from tankarr.failures import LibraryRootUnavailable
from tankarr.readonly_guard import Protection
from tankarr.series_category import SERIES_CATEGORIES

MARKER = ".tankarr-library-id"
# How the main library is named in requests and answers.
MAIN = "default"
ROUTED_CATEGORIES = tuple(item for item in SERIES_CATEGORIES if item != "unknown")
_IDENTITY = re.compile(r"[0-9a-f]{32}")
_READER_KEY = re.compile(r"//([0-9a-f]{16})/(.+)", re.DOTALL)


class LibraryRootError(ValueError):
    """A request about a library folder that cannot be carried out."""


@dataclass(frozen=True)
class LibraryRoot:
    id: str
    path: Path
    label: str
    identity: str
    categories: tuple[str, ...] = ()
    # How the reader sees this folder: a path, or a library id for Komga.
    reader_library: str = ""

    def scoped_settings(self, settings: Settings) -> Settings:
        """The same settings, with this folder in place of the main library."""

        return settings.model_copy(
            update={
                "library_dir": self.path,
                "reader_library_path": self.reader_library,
                "komga_library_id": self.reader_library or None,
            }
        )


def reader_key(root: LibraryRoot | None, relative: str) -> str:
    """Name one file to the reader layer: relative to the main library, or
    ``//<folder id>/<relative path>``. A relative path never starts with ``/``."""

    return relative if root is None else f"//{root.id}/{relative}"


def split_reader_key(key: str) -> tuple[str | None, str]:
    match = _READER_KEY.fullmatch(key)
    return (match.group(1), match.group(2)) if match else (None, key)


def _within(path: Path, other: Path) -> bool:
    return path == other or other in path.parents


def same_storage(path: Path, other: Path) -> bool:
    """Whether ``path`` is ``other`` or below it, also through a bind mount."""

    try:
        target = other.stat()
    except OSError:
        return False
    for candidate in (path, *path.parents):
        try:
            if os.path.samestat(candidate.stat(), target):
                return True
        except OSError:
            continue
    return False


def read_marker(path: Path) -> str | None:
    """The identity in one folder's marker; ``None`` when it has no marker."""

    marker = path / MARKER
    try:
        if marker.is_symlink():
            raise LibraryRootUnavailable(
                f"The library marker is a symbolic link: {marker}"
            )
        value = marker.read_text(encoding="utf-8").strip().lower()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise LibraryRootUnavailable(
            f"The library marker cannot be read: {marker}"
        ) from exc
    if not _IDENTITY.fullmatch(value):
        raise LibraryRootUnavailable(f"The library marker is damaged: {marker}")
    return value


class LibraryRoots:
    def __init__(self, settings: Settings, database: Database):
        self.settings = settings
        self.database = database

    # ------------------------------ reading --------------------------------

    @staticmethod
    def _decode(row: Any) -> LibraryRoot:
        return LibraryRoot(
            id=str(row["id"]),
            path=Path(row["path"]),
            label=str(row["label"]),
            identity=str(row["identity"]),
            categories=tuple(json.loads(row["categories_json"])),
            reader_library=str(row["reader_library"]),
        )

    def additional(self) -> list[LibraryRoot]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM library_root ORDER BY lower(label), path"
            ).fetchall()
        return [self._decode(row) for row in rows]

    def get(self, root_id: str) -> LibraryRoot:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM library_root WHERE id=?", (root_id,)
            ).fetchone()
        if row is None:
            raise KeyError(root_id)
        return self._decode(row)

    def of_series(self, manga: dict[str, Any] | str) -> LibraryRoot | None:
        """The additional folder of one series, or ``None`` for the main library."""

        known = {"id": manga} if isinstance(manga, str) else manga
        # The row, not the copy in the caller's hands: the series may have moved
        # since. The copy only counts for a series that is already deleted.
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT library_root_id FROM manga WHERE id=?", (str(known["id"]),)
            ).fetchone()
        root_id = (known if row is None else dict(row)).get("library_root_id")
        if not root_id:
            return None
        try:
            return self.get(str(root_id))
        except KeyError as exc:
            # Never fall back to the main library: its files are not these.
            raise LibraryRootUnavailable(
                "The library folder of this series is no longer configured"
            ) from exc

    def folder_of_series(self, manga: dict[str, Any] | str) -> Path:
        """The configured folder of a series, without checking its marker."""

        root = self.of_series(manga)
        return self.settings.library_dir if root is None else root.path

    def holding(self, path: Path) -> LibraryRoot | None:
        return next(
            (root for root in self.additional() if _within(path, root.path)), None
        )

    def resolve(self, root: LibraryRoot) -> Path:
        """The folder of ``root`` once its marker proves it is really there."""

        try:
            resolved = root.path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise LibraryRootUnavailable(
                f"Library folder {root.label} is unavailable: {root.path}"
            ) from exc
        if resolved != root.path or not resolved.is_dir():
            raise LibraryRootUnavailable(
                f"Library folder {root.label} is no longer a plain folder: {root.path}"
            )
        identity = read_marker(resolved)
        if identity is None:
            raise LibraryRootUnavailable(
                f"Library folder {root.label} has no {MARKER} file; its disk may "
                f"not be mounted at {root.path}"
            )
        if identity != root.identity:
            raise LibraryRootUnavailable(
                f"Library folder {root.label} holds another library: {root.path}"
            )
        return resolved

    def available(self, root: LibraryRoot) -> bool:
        try:
            self.resolve(root)
        except LibraryRootUnavailable:
            return False
        return True

    def placements(self) -> dict[str, str]:
        """The folder id of every series outside the main library."""

        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id, library_root_id FROM manga "
                "WHERE library_root_id IS NOT NULL"
            ).fetchall()
        return {str(row["id"]): str(row["library_root_id"]) for row in rows}

    def series_outside(self, root_id: str | None) -> set[str]:
        """Series in any folder but this one; ``None`` is the main library."""

        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id FROM manga WHERE library_root_id IS NOT ?", (root_id,)
            ).fetchall()
        return {str(row["id"]) for row in rows}

    def route(self, category: str) -> str | None:
        """The folder new series of one category go to; ``None`` is the main one."""

        found = next(
            (root.id for root in self.additional() if category in root.categories),
            None,
        )
        # A series of unknown kind must not bring an unused main library back.
        if found is None and category == "unknown" and self.main_unused():
            return self.route("manga")
        return found

    def main_unused(self) -> bool:
        """Whether every kind of series has a folder and none is in the main one."""

        covered = {item for root in self.additional() for item in root.categories}
        if not covered.issuperset(ROUTED_CATEGORIES):
            return False
        with self.database.connect() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM manga WHERE library_root_id IS NULL LIMIT 1"
                ).fetchone()
                is None
            )

    def listing(self) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            counts = {
                row["library_root_id"]: int(row["count"])
                for row in connection.execute(
                    "SELECT library_root_id, COUNT(*) AS count FROM manga "
                    "GROUP BY library_root_id"
                )
            }
        result = [
            {
                "id": MAIN,
                "path": str(self.settings.library_dir),
                "label": "",
                "main": True,
                "categories": [],
                "reader_library": "",
                "series": counts.get(None, 0),
                "available": self.settings.library_dir.is_dir(),
                "reason": None,
                **self._space(self.settings.library_dir),
            }
        ]
        for root in self.additional():
            reason = None
            try:
                self.resolve(root)
            except LibraryRootUnavailable as exc:
                reason = str(exc)
            result.append(
                {
                    "id": root.id,
                    "path": str(root.path),
                    "label": root.label,
                    "main": False,
                    "categories": list(root.categories),
                    "reader_library": root.reader_library,
                    "series": counts.get(root.id, 0),
                    "available": reason is None,
                    "reason": reason,
                    **(self._space(root.path) if reason is None else self._no_space()),
                }
            )
        return result

    @staticmethod
    def _no_space() -> dict[str, int | None]:
        return {"free_bytes": None, "total_bytes": None}

    @classmethod
    def _space(cls, path: Path) -> dict[str, int | None]:
        try:
            usage = os.statvfs(path)
        except OSError:
            return cls._no_space()
        return {
            "free_bytes": usage.f_bavail * usage.f_frsize,
            "total_bytes": usage.f_blocks * usage.f_frsize,
        }

    # ------------------------------ changing -------------------------------

    def _reserved(self) -> list[tuple[str, Path]]:
        from tankarr.service import LEGACY_LIBRARY_ROOTS

        settings = self.settings
        reserved: list[tuple[str, Path | None]] = [
            ("the main library", settings.library_dir),
            ("the data folder", settings.data_dir),
            ("the import folder", settings.import_dir),
            ("the torrent download folder", settings.torrent_download_dir),
            ("the Usenet download folder", settings.usenet_download_dir),
            ("the backup folder", settings.backup_directory),
            *(
                ("an earlier location of the main library", path)
                for path in (*LEGACY_LIBRARY_ROOTS, *settings.legacy_library_root_paths)
            ),
            *(
                (f"the library folder {root.label}", root.path)
                for root in self.additional()
            ),
        ]
        return [(name, Path(path)) for name, path in reserved if path is not None]

    def _checked_folder(self, raw_path: str, share_readonly: bool) -> Path:
        text = str(raw_path or "").strip()
        if not text:
            raise LibraryRootError("Enter the folder of the library")
        path = Path(text)
        if not path.is_absolute():
            raise LibraryRootError("The folder must be an absolute path")
        if path.is_symlink():
            raise LibraryRootError("The folder must not be a symbolic link")
        if not path.is_dir():
            raise LibraryRootError(f"Folder not found: {path}")
        resolved = path.resolve()
        if resolved == Path(resolved.anchor):
            raise LibraryRootError("The root of the file system cannot be a library")
        if any(part.startswith(".tankarr-") for part in resolved.parts):
            raise LibraryRootError("A library cannot be inside a recycle folder")
        for name, other in self._reserved():
            reserved = other.resolve()
            if (
                _within(resolved, reserved)
                or _within(reserved, resolved)
                or same_storage(resolved, reserved)
                or same_storage(reserved, resolved)
            ):
                raise LibraryRootError(f"The folder overlaps {name} ({other})")
        shared = Protection(self.database).overlap(resolved)
        if shared is not None and not share_readonly:
            raise LibraryRootError(
                f"The folder overlaps a read-only library ({shared.path}). Confirm "
                "that new series are saved next to its books to use it anyway"
            )
        if not os.access(resolved, os.R_OK | os.W_OK | os.X_OK):
            raise LibraryRootError(f"Tankarr cannot write to {resolved}")
        return resolved

    def _checked_categories(
        self, categories: Iterable[str], *, owner: str | None
    ) -> list[str]:
        selected = list(dict.fromkeys(str(item) for item in categories))
        unknown = [item for item in selected if item not in ROUTED_CATEGORIES]
        if unknown:
            raise LibraryRootError(f"Unknown kind of series: {', '.join(unknown)}")
        for root in self.additional():
            taken = set(selected) & set(root.categories)
            if root.id != owner and taken:
                raise LibraryRootError(
                    f"New {', '.join(sorted(taken))} series already go to {root.label}"
                )
        return selected

    @staticmethod
    def _checked_text(value: str, limit: int) -> str:
        return " ".join(str(value or "").split())[:limit]

    def _claim(self, path: Path) -> str:
        """Read or write the marker that proves this folder is mounted."""

        try:
            identity = read_marker(path)
            main = read_marker(self.settings.library_dir)
        except LibraryRootUnavailable as exc:
            raise LibraryRootError(str(exc)) from exc
        if identity is not None:
            known = {root.identity for root in self.additional()} | {main}
            if identity in known:
                raise LibraryRootError(
                    "This folder carries the marker of a library that is already "
                    "configured, so it is the same storage or a copy of it"
                )
            return identity
        identity = uuid.uuid4().hex
        temporary = path / f"{MARKER}.{uuid.uuid4().hex}.tmp"
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                handle.write(f"{identity}\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path / MARKER)
            fsync_directory(path)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise LibraryRootError(
                f"Tankarr cannot write to {path}: {exc.strerror or exc}"
            ) from exc
        return identity

    def add(
        self,
        path: str,
        label: str = "",
        categories: Iterable[str] = (),
        reader_library: str = "",
        share_readonly: bool = False,
    ) -> dict[str, Any]:
        resolved = self._checked_folder(path, share_readonly)
        selected = self._checked_categories(categories, owner=None)
        identity = self._claim(resolved)
        root_id = secrets.token_hex(8)
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO library_root (id, path, label, identity, "
                "categories_json, reader_library, created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    root_id,
                    str(resolved),
                    self._checked_text(label, 120) or resolved.name,
                    identity,
                    json.dumps(selected),
                    self._checked_text(reader_library, 300),
                    utc_now(),
                ),
            )
        return next(item for item in self.listing() if item["id"] == root_id)

    def update(
        self,
        root_id: str,
        *,
        label: str | None = None,
        categories: Iterable[str] | None = None,
        reader_library: str | None = None,
    ) -> dict[str, Any]:
        current = self.get(root_id)
        selected = (
            list(current.categories)
            if categories is None
            else self._checked_categories(categories, owner=root_id)
        )
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE library_root SET label=?, categories_json=?, "
                "reader_library=? WHERE id=?",
                (
                    current.label
                    if label is None
                    else self._checked_text(label, 120) or current.path.name,
                    json.dumps(selected),
                    current.reader_library
                    if reader_library is None
                    else self._checked_text(reader_library, 300),
                    root_id,
                ),
            )
        return next(item for item in self.listing() if item["id"] == root_id)

    def remove(self, root_id: str) -> dict[str, Any]:
        """Forget an empty folder. Its files and its recycle bin stay on disk."""

        root = self.get(root_id)
        prefix = f"{root.path}{os.sep}"
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            series = connection.execute(
                "SELECT COUNT(*) FROM manga WHERE library_root_id=?", (root_id,)
            ).fetchone()[0]
            if series:
                raise LibraryRootError(
                    f"{root.label} still holds {series} series; move or remove "
                    "them first"
                )
            pending = any(
                str(row["manifest_path"]).startswith(prefix)
                for row in connection.execute(
                    "SELECT manifest_path FROM deletion_operation"
                )
            ) or any(
                json.loads(row["scope_json"]).get("library_root") == str(root.path)
                for row in connection.execute(
                    "SELECT scope_json FROM series_deletion_request"
                )
            )
            if pending:
                raise LibraryRootError(
                    f"Tankarr is still finishing deletions in {root.label}; try "
                    "again in a few minutes"
                )
            if connection.execute(
                "SELECT 1 FROM library_move WHERE source_root=? OR target_root=?",
                (root_id, root_id),
            ).fetchone():
                raise LibraryRootError(
                    f"A series is still being moved from or to {root.label}"
                )
            connection.execute("DELETE FROM library_root WHERE id=?", (root_id,))
        return {"removed": root_id}

    def place(self, manga_id: str, root_id: str | None) -> None:
        """Choose the folder of a series that was just added and has no files."""

        with self.database.connect() as connection:
            connection.execute(
                "UPDATE manga SET library_root_id=? WHERE id=? AND NOT EXISTS "
                "(SELECT 1 FROM chapter_release WHERE manga_id=manga.id "
                "AND library_path IS NOT NULL AND library_path<>'')",
                (root_id, manga_id),
            )

    def requested(self, choice: str | None, category: Callable[[], str]) -> str | None:
        """The folder id for a new series: chosen by hand, or by its category."""

        if choice in (None, "", "automatic"):
            return self.route(category())
        if choice == MAIN:
            return None
        try:
            return self.get(str(choice)).id
        except KeyError as exc:
            raise LibraryRootError("That library folder does not exist") from exc


__all__ = [
    "MAIN",
    "MARKER",
    "ROUTED_CATEGORIES",
    "LibraryRoot",
    "LibraryRootError",
    "LibraryRoots",
    "read_marker",
    "reader_key",
    "same_storage",
    "split_reader_key",
]
