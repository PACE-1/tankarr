"""Which files belong to a read-only library, whatever path they are seen under.

A read-only library may share its storage with a library folder: the folder
``/media/comics`` that Tankarr writes to and the read-only mount
``/collections/comics`` can hold the very same files. Their paths have nothing
in common, so every check here compares the storage itself: device and inode of
a folder and its parents, the place a mount shows, and the inode, size and
modification time recorded for each adopted book.

The rules, applied by everything that retires, renames, overwrites or deletes:

* An adopted book is never touched.
* A file that no release claims is never touched inside a read-only library.
* Artwork inside a read-only library is only replaced or removed when Tankarr
  wrote it there itself (``record``).
* While a read-only library is not available, no untracked file is touched in
  any folder: nothing can tell which of them it holds.

Two network mounts have device numbers of their own, also when the server shows
the same files in both. They are compared by server and exported path. Where that
says nothing (NFS beside SMB, two names of one server, two SMB shares), the
folder is ``unclear`` against that library: no untracked file and no artwork of
unknown origin is touched there.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
from collections import defaultdict
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tankarr.database import AdoptedFileProtected, Database

logger = logging.getLogger(__name__)

# Where each read-only library was last seen: {root id: {"inode", "place"}}.
PLACES_SETTING = "__readonly_library_places"
# Files Tankarr wrote inside a read-only library: ["inode:size:mtime_ns"].
WRITTEN_SETTING = "__readonly_library_own_files"
MOUNTINFO = Path("/proc/self/mountinfo")
_ESCAPE = re.compile(r"\\([0-7]{3})")

# Protocols keep dates with different precision; FAT-like servers to 2 seconds.
_MTIME_TOLERANCE_NS = 2_000_000_000

_NFS = frozenset({"nfs", "nfs4", "ceph"})  # "server:/exported/path"
_SMB = frozenset({"cifs", "smb3", "smbfs"})  # "//server/share/path"
_NETWORK = (
    _NFS
    | _SMB
    | {
        "9p",
        "afs",
        "davfs",
        "fuse.davfs",
        "fuse.davfs2",
        "fuse.glusterfs",
        "fuse.rclone",
        "fuse.smbnetfs",
        "fuse.sshfs",
        "glusterfs",
        "virtiofs",
    }
)


@dataclass(frozen=True)
class Place:
    """One path inside its file system, independent of where it is mounted."""

    device: str  # major:minor; may change when the file system is mounted again
    source: str
    path: str


@dataclass
class _Root:
    id: str
    label: str
    path: Path
    relative_paths: set[str]
    available: bool = False
    # (device, inode) while available; the device is None from the record.
    identity: tuple[int | None, int] | None = None
    place: Place | None = None


def _place(device: str, source: str, path: str) -> Place:
    """A place; that of a network share under its server, for every mount.

    ``source`` is "<type> <what is mounted>". Two mounts of one share, or of a
    folder and a folder inside it, get another device number each time.
    """

    kind, _, name = source.partition(" ")
    if kind in _NFS and ":/" in name:
        server, _, exported = name.partition(":/")
        path = os.path.normpath(f"/{f'{exported}/{path}'.lstrip('/')}")
        return Place("", f"{kind} {server.casefold()}", path)
    if kind in _SMB and name.startswith(("//", "\\\\")):
        server, _, shared = name.replace("\\", "/").strip("/").partition("/")
        share, _, inner = shared.partition("/")
        # Some kernels name the mounted folder of the share here as well.
        if not (inner and _below(path, f"/{inner}")):
            path = f"/{inner}/{path}"
        return Place(
            "",
            f"{kind} {server.casefold()}/{share.casefold()}",
            os.path.normpath(f"/{path.lstrip('/')}"),
        )
    return Place(device, source, path)


def _is_network(place: Place) -> bool:
    return place.source.partition(" ")[0] in _NETWORK


def _comparable(place: Place, other: Place) -> bool:
    """Whether the paths of two network places say if one holds the other."""

    if (place.device, place.source) != (other.device, other.source):
        return False
    # An SMB server takes "Comics" and "comics" for one folder.
    one, two = place.path.casefold(), other.path.casefold()
    return (
        place.source.partition(" ")[0] not in _SMB
        or not (_below(one, two) or _below(two, one))
        or _below(place.path, other.path)
        or _below(other.path, place.path)
    )


def _mounts() -> list[tuple[str, Place]]:
    """Every mount point with the place it shows; empty where unknown."""

    try:
        lines = MOUNTINFO.read_text("utf-8", "surrogateescape").splitlines()
    except OSError:
        return []
    mounts = []
    for line in lines:
        fields = line.split(" ")
        try:
            tail = fields.index("-")
            device, shown, point = fields[2:5]
            source = f"{fields[tail + 1]} {fields[tail + 2]}"
        except (ValueError, IndexError):
            continue
        shown, point = (
            _ESCAPE.sub(lambda match: chr(int(match[1], 8)), value)
            for value in (shown, point)
        )
        mounts.append((point, _place(device, source, shown)))
    return mounts


def _below(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def _inside(place: Place, folder: Place, *, recorded: bool) -> bool:
    same = place.source == folder.source and (recorded or place.device == folder.device)
    return same and _below(place.path, folder.path)


class Protection:
    """The read-only libraries as they are now. Use it for one operation."""

    def __init__(self, database: Database, forgotten: Iterable[dict[str, Any]] = ()):
        """``forgotten``: adoptions that were deleted together with a series."""

        self.roots: list[_Root] = []
        self._files: dict[int, list[tuple[int, int]]] = defaultdict(list)
        self._folders: dict[int, set[str]] = defaultdict(set)
        self._named: dict[tuple[str, int], list[int]] = defaultdict(list)
        self._page_folders: list[tuple[str, Path]] = []
        self._written: set[str] = set()
        self._shared: dict[str, bool] = {}
        self._unclear: dict[str, bool] = {}
        self._mounts: list[tuple[str, Place]] = []
        with database.connect() as connection:
            rows = connection.execute(
                "SELECT id, path, label FROM readonly_library_root"
            ).fetchall()
            if not rows:
                return
            books = connection.execute(
                "SELECT root_id, relative_path, format, size, mtime_ns, inode "
                "FROM adopted_file"
            ).fetchall()
        self._mounts = _mounts()
        adopted: dict[str, set[str]] = defaultdict(set)
        for book in (*books, *forgotten):
            adopted[str(book["root_id"])].add(str(book["relative_path"]))
            relative = Path(str(book["relative_path"]))
            if book["format"] == "folder":
                self._page_folders.append((str(book["root_id"]), relative))
            else:
                self._named[relative.name, int(book["size"])].append(
                    int(book["mtime_ns"])
                )
            if book["inode"] is None:
                continue
            if book["format"] == "folder":
                self._folders[int(book["inode"])].add(str(book["root_id"]))
            else:
                self._files[int(book["inode"])].append(
                    (int(book["size"]), int(book["mtime_ns"]))
                )
        places = self._setting(database, PLACES_SETTING, {})
        self._written = set(self._setting(database, WRITTEN_SETTING, []))
        for row in rows:
            root = _Root(
                str(row["id"]),
                str(row["label"]),
                Path(row["path"]),
                adopted[str(row["id"])],
            )
            self._locate(root, places.get(root.id))
            self.roots.append(root)
        current = {
            root.id: {
                "inode": root.identity[1],
                "place": [root.place.source, root.place.path] if root.place else None,
            }
            for root in self.roots
            if root.identity is not None
        }
        if current != places:
            with suppress(sqlite3.OperationalError):  # busy: the next one records it
                database.save_setting(PLACES_SETTING, json.dumps(current))

    @staticmethod
    def _setting(database: Database, key: str, default: Any) -> Any:
        try:
            value = json.loads(database.get_setting(key) or "null")
        except ValueError:
            return default
        return value if isinstance(value, type(default)) else default

    def _locate(self, root: _Root, record: dict[str, Any] | None) -> None:
        """Find the root, or fall back to where it was seen last."""

        try:
            info = None if root.path.is_symlink() else root.path.stat()
        except OSError:
            info = None
        if info is not None and stat.S_ISDIR(info.st_mode):
            root.available = self._is_the_library(root, info, record)
        if root.available and info is not None:
            root.identity = (info.st_dev, info.st_ino)
            root.place = self._place(root.path)
        elif record is not None:
            root.identity = (None, int(record["inode"]))
            if record.get("place"):
                source, path = record["place"]
                root.place = _place("", str(source), str(path))

    @staticmethod
    def _is_the_library(
        root: _Root, info: os.stat_result, record: dict[str, Any] | None
    ) -> bool:
        """Tell the library from the bare mount point it leaves behind."""

        if any(os.path.lexists(root.path / path) for path in root.relative_paths):
            return True
        seen_here = record is not None and int(record["inode"]) == info.st_ino
        if not root.relative_paths and record is not None:
            return seen_here
        try:
            with os.scandir(root.path) as entries:
                filled = next(entries, None) is not None
        except OSError:
            return False
        return filled and (seen_here or not root.relative_paths)

    def _place(self, path: Path) -> Place | None:
        real = os.path.realpath(path)
        best: tuple[str, Place] | None = None
        for point, shown in self._mounts:
            # The last of several mounts at one point hides the others.
            if _below(real, point) and (best is None or len(point) >= len(best[0])):
                best = (point, shown)
        if best is None:
            return None
        point, shown = best
        rest = os.path.relpath(real, point)
        return Place(
            shown.device, shown.source, os.path.normpath(os.path.join(shown.path, rest))
        )

    # ------------------------------- questions ------------------------------

    @property
    def active(self) -> bool:
        return bool(self.roots)

    @property
    def unavailable(self) -> list[str]:
        """The read-only libraries that cannot be compared with now."""

        return [root.label for root in self.roots if not root.available]

    def _holders(self, path: Path) -> list[tuple[_Root, str]]:
        """Every read-only library that holds ``path``, with the path inside it."""

        real = Path(os.path.realpath(path))
        found: dict[str, tuple[_Root, str]] = {}
        for folder in (real, *real.parents):
            try:
                info = folder.stat()
            except OSError:
                continue
            for root in self.roots:
                if root.identity is None or root.id in found:
                    continue
                device, inode = root.identity
                if inode == info.st_ino and device in (None, info.st_dev):
                    found[root.id] = (root, real.relative_to(folder).as_posix())
        # A folder that is mounted on its own has no parent to compare with.
        place = self._place(real)
        for root in self.roots if place is not None else ():
            if (
                root.id not in found
                and root.place is not None
                and _inside(place, root.place, recorded=not root.available)
            ):
                inner = os.path.relpath(place.path, root.place.path)
                found[root.id] = (root, inner)
        return list(found.values())

    def shares(self, path: Path) -> bool:
        """Whether ``path`` lies inside a read-only library."""

        if not self.active:
            return False
        key = str(path)
        if key not in self._shared:
            self._shared[key] = bool(self._holders(path))
        return self._shared[key]

    def unclear(self, path: Path) -> bool:
        """Whether ``path`` may lie in a read-only library without a sign of it.

        Both are on network mounts that cannot be compared. Not so when they are
        one mount, or when one server exports them to one protocol under two
        paths; an SMB share name is no path, so two shares can still overlap.
        """

        if not self.active:
            return False
        key = str(path)
        if key not in self._unclear:
            real = Path(os.path.realpath(path))
            place = self._place(real)
            self._unclear[key] = (
                place is not None
                and _is_network(place)
                and any(
                    root.place is not None
                    and _is_network(root.place)
                    and not _comparable(place, root.place)
                    for root in self.roots
                )
            )
        return self._unclear[key]

    def adopted(self, path: Path) -> bool:
        """Whether ``path`` is an adopted book, or a page in an adopted folder."""

        if not self.active:
            return False
        try:
            info = path.lstat()
        except OSError:
            return False
        if (info.st_size, info.st_mtime_ns) in self._files.get(info.st_ino, ()):
            return True
        if self._folders and any(
            self._adopted_folder(folder) for folder in (path, *path.parents)
        ):
            return True
        for root, relative in self._holders(path) if self.shares(path.parent) else ():
            inner = Path(relative)
            if any(
                item.as_posix() in root.relative_paths
                for item in (inner, *inner.parents)
            ):
                return True
        return self.unclear(path) and self._looks_adopted(path, info)

    def _looks_adopted(self, path: Path, info: os.stat_result) -> bool:
        """The adopted book of this name, size and date, or a page of one.

        For a network mount whose inodes and exported path say nothing.
        """

        if any(
            abs(info.st_mtime_ns - known) <= _MTIME_TOLERANCE_NS
            for known in self._named.get((path.name, info.st_size), ())
        ):
            return True
        roots = {root.id: root for root in self.roots}
        for root_id, relative in self._page_folders:
            root = roots.get(root_id)
            for folder in (path, *path.parents) if root is not None else ():
                if folder.name != relative.name:
                    continue
                page = root.path / relative / path.relative_to(folder)
                if not root.available or os.path.lexists(page):
                    return True
        return False

    def _adopted_folder(self, folder: Path) -> bool:
        try:
            info = folder.stat()
        except OSError:
            return False
        holders = self._folders.get(info.st_ino, ())
        return stat.S_ISDIR(info.st_mode) and any(
            root.id in holders
            and (root.identity is None or root.identity[0] in (None, info.st_dev))
            for root in self.roots
        )

    def untracked_allowed(self, path: Path) -> bool:
        """Whether a file or folder that nothing claims may be cleaned up."""

        return not self.active or not (
            self.unavailable
            or self.shares(path)
            or self.unclear(path)
            or self.adopted(path)
        )

    def _maybe_shares(self, path: Path) -> bool:
        return (
            self.shares(path)
            or self.unclear(path)
            or any(root.identity is None for root in self.roots)
        )

    def owned(self, path: Path) -> bool:
        """Whether an existing file belongs to the operator, not to Tankarr.

        For files no release claims: artwork, and a file that already sits
        where a new book should go.
        """

        if not self.active:
            return False
        try:
            info = path.lstat()
        except OSError:
            return False
        if self.adopted(path):
            return True
        return _written_key(info) not in self._written and self._maybe_shares(
            path.parent
        )

    def is_root(self, folder: Path) -> bool:
        """Whether ``folder`` is a whole read-only library or adopted book."""

        if not self.active:
            return False
        try:
            info = folder.stat()
        except OSError:
            return False
        return self._adopted_folder(folder) or any(
            root.identity is not None
            and root.identity[1] == info.st_ino
            and root.identity[0] in (None, info.st_dev)
            for root in self.roots
        )

    def refuse_adopted(self, paths: Iterable[Path]) -> None:
        for path in paths:
            if self.adopted(path):
                raise AdoptedFileProtected(
                    f"This file belongs to a read-only library and stays as it is: {path}"
                )

    def refuse_owned(self, path: Path) -> None:
        """Refuse to claim a file that was there before Tankarr."""

        if self.owned(path):
            raise AdoptedFileProtected(
                "A file of a read-only library is already at this place and stays "
                f"as it is: {path}"
            )

    # ------------------------------ whole folders ---------------------------

    def overlap(self, folder: Path) -> _Root | None:
        """A read-only library that shares storage with ``folder``."""

        return next((root for root in self.roots if self._overlaps(root, folder)), None)

    def _overlaps(self, root: _Root, folder: Path) -> bool:
        if any(holder.id == root.id for holder, _ in self._holders(folder)):
            return True
        real = Path(os.path.realpath(folder))
        if real in Path(os.path.realpath(root.path)).parents:
            return True
        place = self._place(real)
        return (
            place is not None
            and root.place is not None
            and _inside(root.place, place, recorded=not root.available)
        )

    def sole_guard(self, root_id: str, folders: Iterable[Path]) -> Path | None:
        """A library folder whose files only this read-only library protects."""

        root = next((item for item in self.roots if item.id == root_id), None)
        if root is None:
            return None
        if root.available and any(
            holder.id != root_id for holder, _ in self._holders(root.path)
        ):
            return None
        return next((item for item in folders if self._overlaps(root, item)), None)


def _written_key(info: os.stat_result) -> str:
    return f"{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


class ReadOnlyGuard:
    def __init__(self, database: Database):
        self.database = database

    def protection(self, forgotten: Iterable[dict[str, Any]] = ()) -> Protection:
        return Protection(self.database, forgotten)

    def remember_root(self, root_id: str, path: Path) -> None:
        """Note where a new read-only library is, even while it is empty."""

        places = Protection._setting(self.database, PLACES_SETTING, {})
        places[root_id] = {"inode": path.stat().st_ino, "place": None}
        self.database.save_setting(PLACES_SETTING, json.dumps(places))
        self.protection()

    def record(self, paths: Iterable[Path]) -> None:
        """Remember files Tankarr just wrote inside a read-only library.

        Renaming keeps inode, size and modification time, so the record follows
        a file. Losing a record only means that the file is left alone.
        """

        protection = self.protection()
        if not protection.active:
            return
        new = set()
        for path in paths:
            with suppress(OSError):
                if protection._maybe_shares(path.parent):
                    new.add(_written_key(path.lstat()))
        if not new <= protection._written:
            written = sorted(protection._written | new)
            self.database.save_setting(WRITTEN_SETTING, json.dumps(written))


__all__ = ["Protection", "ReadOnlyGuard"]
