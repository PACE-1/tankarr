"""Where library files are, and the checks before Tankarr touches one.

Recorded paths become real ones here, a path must stay inside its library
folder, and the identity file proves that the right folder is mounted.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from tankarr.database import ADOPTED_PROVIDER
from tankarr.failures import (
    LibraryRootUnavailable,
    LibraryUnavailable,
    UnsafeLibraryPath,
)
from tankarr.library_roots import LibraryRoot
from tankarr.naming import final_library_path
from tankarr.service_common import LEGACY_LIBRARY_ROOTS, MANAGED_ARTWORK_SUFFIXES

# One log name for the whole class, wherever a method lives.
logger = logging.getLogger("tankarr.service")


class _FileReferenceSnapshot:
    """Validate a single guard's file claims with one listing per directory.

    Never retained across mutations: directory and symlink evidence is fresh
    for every publication/deletion, without re-statting every ancestor of
    every unrelated book for each incoming chapter.
    """

    def __init__(self, root: Path, legacy_roots: Iterable[Path]):
        self.root = root
        self.root_prefix = str(root).rstrip(os.sep) + os.sep
        self.legacy_prefixes = tuple(
            str(p).rstrip(os.sep) + os.sep for p in legacy_roots
        )
        self.directories: dict[Path, dict[str, os.DirEntry]] = {}
        self.normalized: dict[str, Path] = {}

    def entries(self, directory: Path) -> dict[str, os.DirEntry]:
        if directory in self.directories:
            return self.directories[directory]
        if directory != self.root:
            parent = self.entries(directory.parent)
            entry = parent.get(directory.name)
            if entry is not None:
                if entry.is_symlink():
                    raise UnsafeLibraryPath(
                        f"Refusing symlinked library path component: {directory}"
                    )
                if not entry.is_dir(follow_symlinks=False):
                    raise UnsafeLibraryPath(
                        f"Refusing non-directory library path: {directory}"
                    )
        try:
            with os.scandir(directory) as entries:
                result = {entry.name: entry for entry in entries}
        except FileNotFoundError:
            result = {}
        self.directories[directory] = result
        return result

    def normalize(self, raw: str | Path) -> Path:
        key = os.fspath(raw)
        if key in self.normalized:
            return self.normalized[key]
        path = os.path.abspath(raw)
        if not path.startswith(self.root_prefix):
            for legacy in self.legacy_prefixes:
                if path.startswith(legacy):
                    path = self.root_prefix + path[len(legacy) :]
                    break
        if not path.startswith(self.root_prefix):
            raise UnsafeLibraryPath(
                f"Refusing path outside configured library root: {raw}"
            )
        result = Path(path)
        self.normalized[key] = result
        return result

    def file(self, raw: str | Path, suffixes: Iterable[str] = (".cbz",)) -> Path:
        path = self.normalize(raw)
        if path.suffix.casefold() not in suffixes:
            raise UnsafeLibraryPath(f"Refusing non-library file path: {raw}")
        entry = self.entries(path.parent).get(path.name)
        if entry is not None:
            if entry.is_symlink():
                raise UnsafeLibraryPath(
                    f"Refusing symlinked library path component: {path}"
                )
            if not entry.is_file(follow_symlinks=False):
                raise UnsafeLibraryPath(f"Refusing non-file library path: {path}")
        return path

    def exists(self, path: Path) -> bool:
        return path.name in self.entries(path.parent)


class LibraryPaths:
    """The path methods of ``TankarrService``."""

    def _library_paths_for_chapters(
        self,
        manga: dict[str, Any],
        chapters: list[dict[str, Any]],
        *,
        job_paths: dict[str, list[str]] | None = None,
    ) -> list[Path]:
        result_paths = (
            job_paths
            if job_paths is not None
            else self.database.list_job_result_paths(
                chapter["id"] for chapter in chapters
            )
        )
        paths: set[Path] = set()
        root = self._series_root(manga)
        for chapter in chapters:
            if chapter.get("provider") == ADOPTED_PROVIDER:
                # Adopted books live in a read-only library, never in this one.
                continue
            library_path = chapter.get("library_path")
            job_paths = result_paths.get(chapter["id"], [])
            if not chapter.get("downloaded") and not library_path and not job_paths:
                continue
            expected = self._confined_library_path(
                final_library_path(root, manga, chapter, self._naming()), root
            )
            if library_path:
                managed_path = self._recorded_library_path(str(library_path), root)
            else:
                managed_path = expected
            paths.add(managed_path)
            for suffix in MANAGED_ARTWORK_SUFFIXES:
                sidecar = managed_path.with_suffix(suffix)
                if sidecar.exists():
                    paths.add(self._confined_artwork_sidecar(sidecar, root))
            for raw_path in job_paths:
                job_path = self._recorded_library_path(raw_path, root)
                if job_path != managed_path:
                    raise UnsafeLibraryPath(
                        "Refusing download job result path that does not match "
                        f"the chapter library path: {raw_path}"
                    )
        return sorted(paths, key=str)

    def _assert_library_paths_not_shared(
        self,
        manga_id: str,
        target_chapter_ids: set[str],
        target_paths: list[Path],
    ) -> None:
        if not target_paths:
            return
        targets = set(target_paths)
        root = self._root_holding(target_paths[0])
        snapshot = _FileReferenceSnapshot(root, self._legacy_roots(root))
        folder_id = getattr(self.roots.holding(root), "id", None)
        prefix = f"{root}{os.sep}"

        def elsewhere(owner: dict[str, Any], paths: Iterable[Any]) -> bool:
            # Folders never overlap, so a file of a series in another folder
            # cannot be a target, unless its recorded path says otherwise.
            return owner.get("library_root_id") != folder_id and not any(
                str(path or "").startswith(prefix) for path in paths
            )

        for other_manga, chapter, job_paths in self.database.library_file_references():
            if other_manga["id"] == manga_id and chapter["id"] in target_chapter_ids:
                continue
            if elsewhere(other_manga, [chapter.get("library_path"), *job_paths]):
                continue
            managed = snapshot.file(
                chapter.get("library_path")
                or final_library_path(root, other_manga, chapter, self._naming())
            )
            for raw in job_paths:
                if snapshot.file(raw) != managed:
                    raise UnsafeLibraryPath(
                        "Refusing download job result path that does not match "
                        f"the chapter library path: {raw}"
                    )
            references = {managed}
            for suffix in MANAGED_ARTWORK_SUFFIXES:
                sidecar = managed.with_suffix(suffix)
                if snapshot.exists(sidecar):
                    references.add(snapshot.file(sidecar, MANAGED_ARTWORK_SUFFIXES))
            shared = targets.intersection(references)
            if shared:
                paths = ", ".join(str(path) for path in sorted(shared, key=str))
                raise UnsafeLibraryPath(
                    "Refusing to delete library files referenced by another "
                    f"chapter release: {paths}"
                )

        # One queue can hold thousands of jobs; resolving each job's series
        # again (with its chapter coverage) turned this guard quadratic.
        manga_cache: dict[str, dict[str, Any]] = {}
        pending_jobs = self.database.list_pending_jobs()
        elsewhere_series = self.roots.series_outside(folder_id)
        pending_chapters = self.database.chapters_by_ids(
            job["chapter_id"]
            for job in pending_jobs
            if job["status"] == "queued" and not job.get("planned_path")
        )
        for job in pending_jobs:
            if job["chapter_id"] in target_chapter_ids:
                continue
            if job.get("planned_path"):
                if str(job["manga_id"]) in elsewhere_series and not str(
                    job["planned_path"]
                ).startswith(prefix):
                    continue
                destination = snapshot.file(str(job["planned_path"]))
            elif job["status"] == "queued":
                try:
                    chapter = pending_chapters[job["chapter_id"]]
                    other_id = str(chapter["manga_id"])
                    manga = manga_cache.get(other_id)
                    if manga is None:
                        manga = self.database.get_manga(
                            other_id, include_logical_counts=False
                        )
                        manga_cache[other_id] = manga
                except KeyError as exc:
                    raise UnsafeLibraryPath(
                        f"Refusing deletion while pending job {job['id']} has no "
                        "resolvable manga/chapter destination"
                    ) from exc
                if elsewhere(manga, ()):
                    continue
                destination = snapshot.file(
                    final_library_path(root, manga, chapter, self._naming())
                )
            else:
                raise UnsafeLibraryPath(
                    f"Refusing deletion while active job {job['id']} has no "
                    "recorded planned path"
                )
            if destination in targets:
                raise UnsafeLibraryPath(
                    "Refusing to delete a library file targeted by another "
                    f"{job['status']} download job {job['id']}: {destination}"
                )

    def _recorded_library_path(self, raw_path: str, root: Path) -> Path:
        recorded = Path(raw_path)
        try:
            return self._confined_library_path(recorded, root)
        except UnsafeLibraryPath as original_error:
            for legacy_root in self._legacy_roots(root):
                try:
                    relative = recorded.relative_to(legacy_root)
                except ValueError:
                    continue
                # Old installations persisted the container or host mount root.
                # Preserve the recorded relative path; never infer from a suffix.
                return self._confined_library_path(root / relative, root)
            raise original_error

    def _legacy_roots(self, root: Path) -> tuple[Path, ...]:
        """Earlier locations of the main library; other folders never had one."""

        if self.roots.holding(root) is not None:
            return ()
        return (*LEGACY_LIBRARY_ROOTS, *self.settings.legacy_library_root_paths)

    def _series_root(self, manga: dict[str, Any] | str) -> Path:
        """The verified folder that holds the files of one series."""

        root = self.roots.of_series(manga)
        return self._library_root() if root is None else self._additional_root(root)

    def _root_holding(self, path: Path) -> Path:
        """The verified folder a library path lies in."""

        root = self.roots.holding(path)
        return self._library_root() if root is None else self._additional_root(root)

    def _additional_root(self, root: LibraryRoot) -> Path:
        path = self.roots.resolve(root)
        if root.id in self._roots_awaiting_recovery:
            raise LibraryRootUnavailable(
                f"Library folder {root.label} is back; its interrupted deletions "
                "are checked first"
            )
        return path

    def _operation_root(self, operation: dict[str, Any]) -> Path:
        return self._root_holding(Path(str(operation["manifest_path"])))

    def _library_roots(self) -> list[Path]:
        """The main library and every additional folder that is there now."""

        roots = [self._library_root()]
        for root in self.roots.additional():
            try:
                roots.append(self._additional_root(root))
            except LibraryRootUnavailable:
                continue
        return roots

    def _series_folders(self) -> Callable[[object], Path | None]:
        """Look up the folder of any series, for passes over the whole library.

        ``None`` means that the folder is not there now. Such a series must be
        left alone: its files are out of reach, not gone.
        """

        main = self._library_root()
        placed = self.roots.placements()
        folders: dict[str, Path | None] = {}
        for root in self.roots.additional() if placed else ():
            try:
                folders[root.id] = self._additional_root(root)
            except LibraryRootUnavailable:
                folders[root.id] = None

        def folder(manga_id: object) -> Path | None:
            root_id = placed.get(str(manga_id))
            return main if root_id is None else folders.get(root_id)

        return folder

    def _folder_name(self, path: Path, root: Path) -> str:
        """How the cleanup pages name a folder: absolute outside the main library."""

        if self.roots.holding(root) is not None:
            return str(path)
        return path.relative_to(root).as_posix() or "."

    def _library_root(self) -> Path:
        try:
            root = self.settings.library_dir.resolve(strict=True)
        except FileNotFoundError as exc:
            raise LibraryUnavailable(
                f"Configured library root is unavailable: {self.settings.library_dir}"
            ) from exc
        if not root.is_dir():
            raise LibraryUnavailable(f"Library root is not a directory: {root}")
        with self._library_identity_lock:
            self._validate_library_identity(root)
        return root

    def library_status(self) -> dict[str, Any]:
        try:
            root = self._library_root()
        except LibraryUnavailable as exc:
            return {"available": False, "reason": str(exc)}
        status: dict[str, Any] = {"available": True, "root": str(root)}
        away = [
            {"label": item.label, "path": str(item.path)}
            for item in self.roots.additional()
            if not self.roots.available(item)
        ]
        if away:
            status["folders_away"] = away
        return status

    def _validate_library_identity(self, root: Path) -> None:
        """Bind the configuration to one library and refuse another.

        The same identity is kept in two places: a token in the data
        directory and a marker at the library root. They agree while the
        configured volume is the one the database describes. A first start
        (no files recorded yet) provisions both; a library that carries a
        marker but whose configuration was recreated is adopted. Two cases
        stay closed because the volume may be unmounted, and writing into
        the mount point would silently file the library into the container:
        a token without a marker, and a configuration that already records
        files but finds no identity at all.
        """

        token_path = self.settings.data_dir / ".tankarr-library-id"
        marker_path = root / ".tankarr-library-id"
        if token_path.is_symlink() or marker_path.is_symlink():
            raise LibraryUnavailable("Library identity files must not be symlinks")

        if not token_path.exists() and not marker_path.exists():
            if self.database.has_downloaded_chapters():
                # Files are recorded but neither side carries the identity:
                # this is not a first start, and nothing proves that the
                # mounted folder is the library those records describe.
                raise LibraryUnavailable(
                    "Library identity is not provisioned, yet this configuration "
                    f"already records downloaded files. Mount the library they "
                    f"live in at {root}, or start with an empty data directory "
                    "to adopt a new library."
                )
            self._provision_library_identity(root, token_path, marker_path)
        elif not token_path.exists():
            self._adopt_library_identity(root, token_path, marker_path)
        if not marker_path.exists():
            raise LibraryUnavailable(
                f"Library identity marker is missing at {marker_path}; the library "
                "volume may be unmounted. Mount the library that this configuration "
                f"was created for, or remove {token_path} to adopt a new, empty "
                "library on the next start."
            )
        if not token_path.is_file() or not marker_path.is_file():
            raise LibraryUnavailable("Library identity paths must be regular files")
        expected = self._read_library_identity(token_path)
        actual = self._read_library_identity(marker_path)
        if actual != expected:
            raise LibraryUnavailable(
                "Library identity marker does not match configured storage"
            )

    def _provision_library_identity(
        self, root: Path, token_path: Path, marker_path: Path
    ) -> None:
        """First start: mint an identity and write it to both places."""

        self._assert_identity_writes_allowed(root)
        identity = uuid.uuid4().hex
        # The marker first: it proves the library is mounted and writable
        # before the configuration commits to it.
        self._write_library_identity(marker_path, identity, root)
        self._write_library_identity(token_path, identity, root)
        logger.info("Adopted new library %s (identity %s)", root, identity[:8])

    def _adopt_library_identity(
        self, root: Path, token_path: Path, marker_path: Path
    ) -> None:
        """The library carries a marker but the configuration lost its token
        (a recreated config volume): the marker proves the mount, so the
        configuration adopts it."""

        self._assert_identity_writes_allowed(root)
        identity = self._read_library_identity(marker_path)
        self._write_library_identity(token_path, identity, root)
        logger.info(
            "Adopted existing library %s (identity %s) into this configuration",
            root,
            identity[:8],
        )

    def _assert_identity_writes_allowed(self, root: Path) -> None:
        if self.settings.restored_safe_mode:
            raise LibraryUnavailable(
                "Library identity is not provisioned and restored safe mode "
                f"forbids writing to {root}. Verify the restored installation, "
                "then restart with TANKARR_RESTORED_SAFE_MODE=false."
            )

    @staticmethod
    def _write_library_identity(path: Path, identity: str, root: Path) -> None:
        temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(temporary, "w", encoding="utf-8") as handle:
                handle.write(f"{identity}\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except OSError as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            where = "library directory" if path.parent == root else "data directory"
            raise LibraryUnavailable(
                f"Cannot write the library identity file {path} ({exc.strerror}). "
                f"Make the {where} writable by the user Tankarr runs as "
                "(PUID/PGID in Docker), then restart."
            ) from exc

    @staticmethod
    def _read_library_identity(path: Path) -> str:
        try:
            identity = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise LibraryUnavailable(
                f"Unable to read library identity: {path}"
            ) from exc
        if len(identity) != 32 or any(
            character not in "0123456789abcdef" for character in identity.lower()
        ):
            raise LibraryUnavailable(f"Invalid library identity marker: {path}")
        return identity.lower()

    @staticmethod
    def _confined_library_path(path: Path, root: Path) -> Path:
        resolved = LibraryPaths._confined_regular_file(path, root)
        if resolved.suffix.lower() != ".cbz":
            raise UnsafeLibraryPath(f"Refusing non-CBZ library path: {path}")
        return resolved

    @staticmethod
    def _confined_artwork_sidecar(path: Path, root: Path) -> Path:
        resolved = LibraryPaths._confined_regular_file(path, root)
        if resolved.suffix.lower() not in MANAGED_ARTWORK_SUFFIXES:
            raise UnsafeLibraryPath(f"Refusing non-artwork sidecar path: {path}")
        return resolved

    @staticmethod
    def _confined_regular_file(path: Path, root: Path) -> Path:
        absolute = Path(os.path.abspath(path))
        try:
            lexical_relative = absolute.relative_to(root)
        except ValueError as exc:
            raise UnsafeLibraryPath(
                f"Refusing path outside configured library root: {path}"
            ) from exc
        current = root
        for part in lexical_relative.parts:
            current /= part
            if current.is_symlink():
                raise UnsafeLibraryPath(
                    f"Refusing symlinked library path component: {current}"
                )
        resolved = absolute.resolve(strict=False)
        try:
            relative = resolved.relative_to(root)
        except ValueError as exc:
            raise UnsafeLibraryPath(
                f"Refusing path outside configured library root: {path}"
            ) from exc
        if not relative.parts:
            raise UnsafeLibraryPath("Refusing to delete the library root")
        if resolved.exists() and not resolved.is_file():
            raise UnsafeLibraryPath(f"Refusing non-file library path: {path}")
        return resolved

    def _confined_deletion_path(self, path: Path, root: Path) -> Path:
        if path.suffix.casefold() == ".cbz":
            return self._confined_library_path(path, root)
        return self._confined_artwork_sidecar(path, root)
