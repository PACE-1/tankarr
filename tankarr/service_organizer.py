"""Keeping the library folder tidy: names, duplicates and leftovers.

Moves every tracked file to its standard name, keeps one of several copies of
a chapter, applies naming templates, and finds files and folders that belong
to nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta
from itertools import chain
from pathlib import Path
from time import monotonic
from typing import Any

from tankarr import __version__
from tankarr.archive import publish_without_overwrite, sha256
from tankarr.failures import LibraryUnavailable, UnsafeLibraryPath
from tankarr.library_roots import reader_key
from tankarr.naming import (
    LIBRARY_NAMING_APPLIED_SETTING,
    LIBRARY_NAMING_FORMAT,
    LIBRARY_NAMING_VERSION,
    NamingTemplates,
    final_library_path,
)
from tankarr.service_common import (
    LibraryRelocation,
    LibraryRenameError,
    LocalImportConflict,
    OrphanReviewStale,
)

# One log name for the whole class, wherever a method lives.
logger = logging.getLogger("tankarr.service")


class LibraryOrganizer:
    """The organizer methods of ``TankarrService``."""

    ORPHAN_SUMMARY_MAX_AGE_SECONDS = 600.0

    def library_orphans_summary(self, *, refresh: bool = True) -> dict[str, Any]:
        """The orphan scan for alerts, at most once every ten minutes.

        The full scan stats every tracked file (about a second per 15,000
        files). Status polling must not start that walk: it reads a fresh
        cache, otherwise the last result, otherwise a pending placeholder.
        ``/api/library/orphans`` still scans and fills the cache.
        """

        cached = self._orphan_summary
        if cached is not None and monotonic() - cached[0] < (
            self.ORPHAN_SUMMARY_MAX_AGE_SECONDS
        ):
            return cached[1]
        if not refresh:
            if cached is not None:
                return cached[1]
            return {
                "available": True,
                "count": 0,
                "folders": [],
                "bytes": 0,
                "truncated": False,
                "pending": True,
            }
        return self.library_orphans(folder_limit=5)

    def invalidate_orphan_summary(self) -> None:
        self._orphan_summary = None

    def library_folder_cleanup(self) -> dict[str, Any]:
        """Preview top-level folders without inspecting or opening their books."""
        empty: list[str] = []
        review: list[str] = []
        for root in self._library_roots():
            self._inspect_library_folders(root, empty, review)
        return {
            "empty_count": len(empty),
            "empty_folders": sorted(empty)[:100],
            "review_count": len(review),
            "review_folders": sorted(review)[:100],
        }

    def _inspect_library_folders(
        self, root: Path, empty: list[str], review: list[str]
    ) -> None:
        archives = {".cbz", ".cbr", ".cb7", ".zip", ".rar", ".7z", ".pdf", ".epub"}
        protection = self.readonly_guard.protection()
        with os.scandir(root) as folders:
            for folder in folders:
                if folder.name.startswith(".") or not folder.is_dir(
                    follow_symlinks=False
                ):
                    continue
                name = self._folder_name(root / folder.name, root)
                try:
                    with os.scandir(folder) as items:
                        first = next(items, None)
                        if first is None:
                            if protection.untracked_allowed(root / folder.name):
                                empty.append(name)
                        elif not any(
                            Path(item.name).suffix.casefold() in archives
                            and item.is_file(follow_symlinks=False)
                            for item in chain((first,), items)
                        ):
                            review.append(name)
                except OSError:
                    review.append(name)

    async def delete_empty_library_folders(self, folders: list[str]) -> dict[str, Any]:
        """Remove only named empty folders. rmdir is the final emptiness check."""
        async with self._mutation_lock:
            return await self._finish_import_thread(
                self._delete_empty_library_folders_locked, folders
            )

    def _delete_empty_library_folders_locked(
        self, folders: list[str]
    ) -> dict[str, Any]:
        self.assert_mutations_allowed()
        root = self._library_root()
        selected = list(dict.fromkeys(folders))
        others = set(self._library_roots()[1:])
        for name in selected:
            path = Path(name)
            if (
                path.parent in others
                and str(path) == name
                and not path.name.startswith(".")
            ):
                continue
            if (
                not name
                or name.startswith(".")
                or "/" in name
                or chr(92) in name
                or chr(0) in name
                or Path(name).name != name
            ):
                raise ValueError("Select a visible folder directly under the library")
        return self._remove_empty_library_folders(root, selected)

    def _remove_empty_library_folders(
        self, root: Path, selected: list[str]
    ) -> dict[str, Any]:
        removed, skipped = [], []
        protection = self.readonly_guard.protection()
        for name in selected:
            if not protection.untracked_allowed(root / name):
                skipped.append(name)
                continue
            try:
                # An absolute name is a folder of an additional library folder.
                (root / name).rmdir()
            except OSError:
                skipped.append(name)
            else:
                removed.append(name)
        return {"removed": removed, "skipped": skipped}

    def library_orphans(self, *, folder_limit: int = 100) -> dict[str, Any]:
        """Library files no Tankarr release claims, grouped by folder.

        A series deleted from Tankarr without its files leaves them on disk;
        the reader keeps serving them and the two views of the library drift
        apart silently. Measured live: 27 chapters of a work removed from
        Tankarr stayed in Stump for two days as "stale books". This names
        them so the drift is always visible - the files themselves are only
        removed when the operator says so.
        """

        try:
            roots = self._library_roots()
        except LibraryUnavailable as exc:
            self._orphan_summary = None
            return {"available": False, "reason": str(exc), "count": 0, "folders": []}
        by_folder: dict[str, dict[str, Any]] = {}
        contents: dict[str, dict[Path, tuple[int, int, int, int]]] = {}
        total = 0
        total_bytes = 0
        claims = set(self.database.list_tracked_library_paths())
        untracked = (
            (root, path, identity)
            for root in roots
            for path, identity in self._untracked_cbz_files(root, claims).items()
        )
        for root, path, identity in untracked:
            folder = self._folder_name(path.parent, root)
            size = identity[2]
            entry = by_folder.setdefault(
                folder, {"folder": folder, "files": 0, "bytes": 0, "sample": []}
            )
            contents.setdefault(folder, {})[path] = identity
            entry["files"] += 1
            entry["bytes"] += size
            if len(entry["sample"]) < 3:
                entry["sample"].append(path.name)
            total += 1
            total_bytes += size
        folders = sorted(by_folder.values(), key=lambda item: -item["files"])
        for entry in folders:
            entry["snapshot"] = self._orphan_snapshot(contents[entry["folder"]])
        report = {
            "available": True,
            "count": total,
            "bytes": total_bytes,
            "folders": folders[:folder_limit],
            "truncated": len(folders) > folder_limit,
        }
        # Every scan is the freshest summary there is.
        self._orphan_summary = (
            monotonic(),
            {**report, "folders": folders[:5], "truncated": len(folders) > 5},
        )
        return report

    @staticmethod
    def _orphan_snapshot(files: dict[Path, tuple[int, int, int, int]]) -> str:
        """Fingerprint of the exact files one folder was listed with."""

        listing = sorted((str(path), *identity) for path, identity in files.items())
        return hashlib.sha256(json.dumps(listing).encode("utf-8")).hexdigest()

    @staticmethod
    def _archive_identity(path: Path) -> tuple[int, int, int, int] | None:
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def _untracked_cbz_files(
        self, root: Path, claims: set[str]
    ) -> dict[Path, tuple[int, int, int, int]]:
        protection = self.readonly_guard.protection()
        if protection.unavailable:
            # Any of these files could be one of its books.
            logger.info(
                "Untracked files in %s are left alone while these read-only "
                "libraries are not available: %s",
                root,
                ", ".join(protection.unavailable),
            )
            return {}
        if protection.unclear(root):
            logger.info(
                "Untracked files in %s are left alone: it and a read-only library "
                "are separate network mounts, and may show the same files",
                root,
            )
            return {}
        others = [f"{item.path}{os.sep}" for item in self.roots.additional()]
        prefix = f"{root}{os.sep}"
        if prefix in others:
            claims = {claim for claim in claims if claim.startswith(prefix)}
        elif others:
            claims = {claim for claim in claims if not claim.startswith(tuple(others))}
        tracked: set[Path] = set()
        for recorded in claims:
            try:
                tracked.add(self._recorded_library_path(recorded, root))
            except (UnsafeLibraryPath, ValueError):
                continue
        files = {}
        for parent, folders, names in os.walk(root):
            if protection.shares(Path(parent)) or protection.unclear(Path(parent)):
                folders.clear()
                continue
            folders[:] = [name for name in folders if not name.startswith(".")]
            for name in names:
                if name.startswith(".") or Path(name).suffix.casefold() != ".cbz":
                    continue
                path = Path(parent) / name
                if path in tracked:
                    continue
                identity = self._archive_identity(path)
                if identity is not None and not protection.adopted(path):
                    files[path] = identity
        return files

    def _remove_untracked_cbz_files(
        self,
        targets: dict[Path, tuple[int, int, int, int]],
        claims: set[str],
        *,
        disposition: str,
    ) -> dict[str, Any]:
        current = {
            path: identity
            for path, identity in targets.items()
            if self._archive_identity(path) == identity
        }
        quarantine = self._stage_library_files(
            list(current), disposition=disposition, untracked=True
        )
        try:
            if any(
                self._archive_identity(staged) != current[original]
                for original, staged in quarantine.moved
            ):
                raise ValueError("An untracked archive changed during cleanup")
            self.database.commit_untracked_file_retirement(
                quarantine.operation_id, claims
            )
        except Exception as exc:
            self._handle_deletion_database_exception(quarantine, exc)
            raise
        result = self._commit_file_quarantine(quarantine)
        self.invalidate_orphan_summary()
        return {**result, "moved": [original for original, _ in quarantine.moved]}

    def recycle_leftover_artwork(self, paths: list[Path]) -> None:
        """Set aside posters without a book. Needs the library lock."""

        targets = {
            path: identity
            for path in paths
            if (identity := self._archive_identity(path)) is not None
        }
        claims = set(self.database.list_tracked_library_paths())
        self._remove_untracked_cbz_files(targets, claims, disposition="retain")

    async def recycle_library_orphans(self, reviewed: dict[str, str]) -> dict[str, Any]:
        """Recycle the untracked files of folders the operator reviewed.

        ``reviewed`` maps each folder to the snapshot it was listed with. If
        any of them changed since, nothing is touched.
        """

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            result = await self._finish_import_thread(
                lambda: self._recycle_library_orphans_locked(reviewed)
            )
        # The reader is told after the lock is released: draining receipts
        # takes the same lock.
        result["reader_scan"] = await self._request_komga_reconciliation(
            bool(result["recycled"]) and not result["errors"]
        )
        return result

    def _recycle_library_orphans_locked(
        self, reviewed: dict[str, str]
    ) -> dict[str, Any]:
        roots = self._library_roots()
        claims = set(self.database.list_tracked_library_paths())
        by_folder: dict[str, dict[Path, tuple[int, int, int, int]]] = {
            folder: {} for folder in reviewed
        }
        targets: dict[Path, dict[Path, tuple[int, int, int, int]]] = {}
        for root in roots:
            targets[root] = {}
            for path, identity in self._untracked_cbz_files(root, claims).items():
                folder = self._folder_name(path.parent, root)
                if folder in by_folder:
                    by_folder[folder][path] = identity
                    targets[root][path] = identity
        if any(
            self._orphan_snapshot(files) != reviewed[folder]
            for folder, files in by_folder.items()
        ):
            raise OrphanReviewStale(
                "The untracked files changed since they were listed. Review the "
                "new list and try again; nothing was removed."
            )
        report: dict[str, Any] = {
            "recycled": 0,
            "folders": [],
            "bytes": 0,
            "errors": [],
        }
        for root, files in targets.items():
            result = self._remove_untracked_cbz_files(
                files, claims, disposition="retain"
            )
            parents = {path.parent for path in result["moved"]}
            self._remove_empty_directories(parents, root)
            report["recycled"] += len(result["moved"])
            report["folders"].extend(
                self._folder_name(parent, root) for parent in parents
            )
            report["bytes"] += sum(files[path][2] for path in result["moved"])
            report["errors"].extend(result["cleanup_errors"])
        report["folders"].sort()
        return report

    async def automatic_library_cleanup(self, now: datetime) -> dict[str, int]:
        async with self._mutation_lock:
            self.assert_mutations_allowed()
            counts = await self._finish_import_thread(
                self._automatic_library_cleanup_locked, now
            )
        # Draining receipts takes the same lock, so it runs after the release.
        if counts["archives_recycled"]:
            await self._request_komga_reconciliation(True)
        return counts

    def _automatic_library_cleanup_locked(self, now: datetime) -> dict[str, int]:
        roots = self._library_roots()
        claims = set(self.database.list_tracked_library_paths())
        records_key = "library_cleanup_archive_observations"
        previous = json.loads(self.database.get_setting(records_key) or "{}")
        observations = {}
        cutoff = now - timedelta(days=7)
        recycled = 0
        for root in roots:
            targets = {}
            for path, identity in self._untracked_cbz_files(root, claims).items():
                name = self._reader_key(path, root)
                first_seen, recorded = previous.get(name, (now.timestamp(), None))
                if recorded != list(identity) or first_seen > now.timestamp():
                    first_seen = now.timestamp()
                observations[name] = [first_seen, list(identity)]
                if first_seen <= cutoff.timestamp() and len(targets) < 100:
                    targets[path] = identity
            result = self._remove_untracked_cbz_files(
                targets, claims, disposition="retain"
            )
            if result["cleanup_errors"]:
                raise RuntimeError("Unable to finish recycling untracked archives")
            for path in result["moved"]:
                observations.pop(self._reader_key(path, root), None)
            recycled += len(result["moved"])
        self.database.save_setting(records_key, json.dumps(observations))
        folders = self._remove_empty_library_folders(
            roots[0], self.library_folder_cleanup()["empty_folders"]
        )
        return {
            "archives_recycled": recycled,
            "archives_observed": len(observations),
            "folders_removed": len(folders["removed"]),
            "series_removed": self.database.delete_unused_local_series(
                cutoff.isoformat(), 100
            ),
        }

    def _tracked_library_relative_paths(self) -> tuple[str, ...]:
        folder_of = self._series_folders()
        additional = {root.path: root for root in self.roots.additional()}
        relative_paths: list[str] = []
        for chapter in self.database.list_downloaded_chapters():
            root = folder_of(chapter["manga_id"])
            if root is None:
                continue
            recorded = chapter.get("library_path")
            if not recorded:
                raise UnsafeLibraryPath(
                    f"Downloaded chapter {chapter['id']} has no library path"
                )
            path = self._recorded_library_path(str(recorded), root)
            if path.is_symlink() or not path.is_file():
                raise FileNotFoundError(f"Tracked library file is missing: {path}")
            relative_paths.append(
                reader_key(additional.get(root), path.relative_to(root).as_posix())
            )
        return tuple(dict.fromkeys(relative_paths))

    @staticmethod
    def _series_names_books(chapters: list[dict[str, Any]]) -> bool:
        """Whether this series' filenames carry the book number.

        The name follows the majority of its own files. A series filed into
        books keeps that number even where one extra, a prologue say, sits
        outside every book; a series that is not filed into books drops the
        tag one source happened to attach to a handful of chapters, which
        would otherwise sort those few files away from all their neighbours.
        """

        downloaded = [
            chapter
            for chapter in chapters
            if chapter.get("downloaded") and chapter.get("library_path")
        ]
        if not downloaded:
            return True
        tagged = sum(
            1 for chapter in downloaded if str(chapter.get("volume") or "").strip()
        )
        return tagged * 2 > len(downloaded)

    @staticmethod
    def _chapter_number(chapter: dict[str, Any]) -> str:
        return str(chapter.get("canonical_chapter") or chapter.get("chapter") or "")

    @classmethod
    def _chapters_numbered_per_volume(cls, chapters: list[dict[str, Any]]) -> set[str]:
        """Chapter numbers this series uses in more than one book.

        Their filenames must keep the book number: without it, chapter 1 of
        book 1 and chapter 1 of book 2 would want the same name.
        """

        books: dict[tuple[str, str], set[str]] = defaultdict(set)
        for chapter in chapters:
            number = cls._chapter_number(chapter)
            volume = str(chapter.get("volume") or "").strip()
            if (
                number
                and volume
                and str(chapter.get("release_unit") or "chapter") != "volume"
            ):
                books[(str(chapter.get("language") or ""), number)].add(volume)
        return {number for (_, number), volumes in books.items() if len(volumes) > 1}

    @staticmethod
    def _claimed_volumes(claims: list[tuple[dict[str, Any], Path]]) -> set[str]:
        return {
            volume
            for chapter, _source in claims
            if (volume := str(chapter.get("volume") or "").strip())
        }

    def _one_book_is_unnamed(self, claims: list[tuple[dict[str, Any], Path]]) -> bool:
        """An untagged file beside a tagged one, where numbering restarts."""

        named = [str(chapter.get("volume") or "").strip() for chapter, _ in claims]
        if all(named) or not any(named):
            return False
        books: dict[str, set[str]] = defaultdict(set)
        for release in self.database.list_all_chapters(str(claims[0][0]["manga_id"])):
            number = str(release.get("chapter") or "")
            volume = str(release.get("volume") or "").strip()
            if number and volume:
                books[number].add(volume)
        return any(len(volumes) > 1 for volumes in books.values())

    def _interchangeable_chapter_claims(
        self, claims: list[tuple[dict[str, Any], Path]]
    ) -> list[list[tuple[dict[str, Any], Path]]]:
        """Split the files claiming one chapter number into copies of one chapter.

        A number that appears in two different books is not proof of a
        duplicate: some works restart their numbering in every book. Such
        files are copies of each other only when their pages are identical.
        """

        if len(claims) < 2 or (
            len(self._claimed_volumes(claims)) < 2
            and not self._one_book_is_unnamed(claims)
        ):
            return [claims]
        groups: dict[str, list[tuple[dict[str, Any], Path]]] = defaultdict(list)
        for chapter, source in claims:
            content = self._verified_content_sha256(chapter, source)
            groups[content or f"unverified:{chapter['id']}"].append((chapter, source))
        return list(groups.values())

    def _verified_content_sha256(
        self, chapter: dict[str, Any], source: Path
    ) -> str | None:
        """Hash of the ordered pages of an intact tracked archive, or None."""

        try:
            expected = self._expected_library_digest(chapter)
            if (
                source.is_symlink()
                or not source.is_file()
                or not expected
                or sha256(source) != expected
            ):
                return None
            return self._local_cbz_content_sha256(source)
        except (OSError, ValueError, zipfile.BadZipFile, LocalImportConflict):
            return None

    def _same_verified_content(self, claims: list[tuple[dict[str, Any], Path]]) -> bool:
        contents = {
            self._verified_content_sha256(chapter, source) for chapter, source in claims
        }
        return len(contents) == 1 and None not in contents

    def _retire_duplicate_download(
        self, chapter: dict[str, Any], source: Path | None
    ) -> None:
        """Clear a duplicate's ledger and move its file to the recycle bin."""

        if source is None or not source.exists():
            self.database.forget_duplicate_download(chapter["id"])
            return
        quarantine = self._stage_library_files([source], disposition="retain")
        try:
            self.database.forget_duplicate_download(
                chapter["id"], quarantine.operation_id
            )
        except Exception as exc:
            self._handle_deletion_database_exception(quarantine, exc)
            raise
        result = self._commit_file_quarantine(quarantine)
        if result["cleanup_errors"]:
            raise RuntimeError("; ".join(result["cleanup_errors"]))

    async def _confirm_library_repair_locked(self, confirmation: str) -> None:
        """Refuse a repair whose reviewed preview no longer describes the library."""

        preview = await asyncio.to_thread(
            self._organize_library_files, self._library_root(), True
        )
        if not preview.get("snapshot") or preview["snapshot"] != confirmation:
            raise ValueError(
                "Library repair preview is stale; review a new preview before applying."
            )
        if (
            preview.get("organization_blocked")
            or preview.get("deferred")
            or preview.get("planned_duplicate_removals")
            or preview.get("replacement_files_deferred")
            or any(not action["safe"] for action in preview.get("actions") or [])
        ):
            raise ValueError("Library repair needs manual review; no file was changed.")

    async def organize_library(
        self,
        *,
        dry_run: bool = False,
        confirmation_snapshot: str | None = None,
        reconcile_reader: bool = True,
    ) -> dict[str, Any]:
        """Normalize every tracked download without overwriting library content."""
        if not dry_run:
            self._orphan_summary = None

        if not dry_run and getattr(self.settings, "restored_safe_mode", False):
            self.assert_mutations_allowed()
        komga_prepare: dict[str, Any] | None = None
        komga_prepare_error: str | None = None
        if (
            reconcile_reader
            and not dry_run
            and bool(getattr(self.komga, "configured", False))
        ):
            if confirmation_snapshot is not None:
                # A stale confirmation must not change the reader's settings.
                async with self._mutation_lock:
                    await self._confirm_library_repair_locked(confirmation_snapshot)
            try:
                komga_prepare = await self.reader.prepare_for_moves()
            except Exception as exc:  # noqa: BLE001 - fail closed only for moves
                komga_prepare_error = f"{type(exc).__name__}: {exc}"
        async with self._mutation_lock:
            if confirmation_snapshot is not None:
                await self._confirm_library_repair_locked(confirmation_snapshot)
            recovery = self.last_deletion_recovery
            if recovery is not None and recovery.get("recovery_blocked"):
                result = self._organization_report(
                    warnings=["Library organization is waiting for deletion recovery"],
                    organization_blocked=True,
                )
            else:
                try:
                    root = self._library_root()
                    if komga_prepare_error:
                        preview = await asyncio.to_thread(
                            self._organize_library_files, root, True
                        )
                        if preview.get("planned_moves"):
                            result = self._organization_report(
                                chapters_scanned=preview["chapters_scanned"],
                                downloaded_files=preview["downloaded_files"],
                                warnings=[
                                    "Library organization needs to rename files, but "
                                    "Komga file hashing could not be verified: "
                                    f"{komga_prepare_error}"
                                ],
                                organization_blocked=True,
                            )
                        else:
                            result = await self._finish_import_thread(
                                self._organize_library_files, root, dry_run
                            )
                    else:
                        result = await self._finish_import_thread(
                            self._organize_library_files, root, dry_run
                        )
                except Exception as exc:  # noqa: BLE001 - expose a durable block
                    result = self._organization_report(
                        warnings=[
                            f"Library organization failed: {type(exc).__name__}: {exc}"
                        ],
                        organization_blocked=True,
                    )
            if not dry_run:
                self.last_library_organization = result
                if result.get("naming_change_pending"):
                    logger.warning(
                        "Library naming templates changed; no file was renamed. "
                        "Review GET /api/library/naming/preview and apply it with "
                        "POST /api/library/naming/apply."
                    )

        if reconcile_reader:
            result["komga_scan"] = await self._request_komga_scan(
                bool(result.get("scan_required")) and not dry_run
            )
        else:
            result["komga_scan"] = {
                "requested": bool(result.get("scan_required")) and not dry_run,
                "triggered": False,
                "deferred": True,
                "reason": "Reader maintenance reconciles the index after startup",
            }
        if komga_prepare is not None:
            result["komga_prepare"] = komga_prepare
        if not dry_run:
            self.last_library_organization = result
        return result

    def _organize_library_files(
        self,
        root: Path,
        dry_run: bool = False,
        manga_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        pending_jobs = [
            job
            for job in self.database.list_pending_jobs()
            if (manga_ids is None or str(job["manga_id"]) in manga_ids)
        ]
        active_jobs = [
            job
            for job in pending_jobs
            if job["status"] in {"running", "downloading", "packaging", "importing"}
        ]
        if active_jobs:
            summary = ", ".join(f"{job['id']} ({job['status']})" for job in active_jobs)
            return self._organization_report(
                warnings=[
                    "Library organization was deferred while downloads are active: "
                    f"{summary}"
                ],
                deferred=True,
            )

        renaming = getattr(self, "_naming_override", None) is not None
        if not dry_run and manga_ids is None and not renaming:
            applied = self._applied_naming()
            if getattr(self, "_applied_naming_unsaved", False):
                self._set_applied_naming(applied)
        if manga_ids is None and not dry_run and not pending_jobs and not renaming:
            skipped = self._organization_skip(root)
            if skipped is not None:
                return skipped

        chapters_scanned = self.database.count_chapters(manga_ids)
        downloaded_files = 0
        unchanged = 0
        hashed = 0
        warnings: list[str] = []
        actions: list[dict[str, Any]] = []
        candidates: list[tuple[dict[str, Any], dict[str, Any], Path, Path]] = []
        desired_owners: dict[Path, list[str]] = {}

        downloaded_by_manga: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for chapter in self.database.list_downloaded_chapters(manga_ids):
            downloaded_by_manga[str(chapter["manga_id"])].append(chapter)
        job_paths = self.database.chapter_job_paths_by_release()
        main_root = root
        folder_of = self._series_folders() if self.roots.additional() else None
        used_roots = {main_root}
        out_of_reach: set[str] = set()
        for manga in self.database.list_manga():
            if manga_ids is not None and str(manga["id"]) not in manga_ids:
                continue
            chapters = downloaded_by_manga.get(str(manga["id"]), [])
            if folder_of is not None:
                root = folder_of(manga["id"])
                if root is None:
                    if chapters:
                        out_of_reach.add(str(manga["id"]))
                    continue
                used_roots.add(root)
            names_books = self._series_names_books(chapters)
            restarted = self._chapters_numbered_per_volume(chapters)
            for chapter in chapters:
                downloaded_files += 1
                recorded = chapter.get("library_path")
                if not recorded:
                    warnings.append(
                        f"Downloaded chapter {chapter['id']} has no recorded library path"
                    )
                    continue
                try:
                    source = self._recorded_library_path(str(recorded), root)
                    named = (
                        chapter
                        if names_books
                        or not chapter.get("volume")
                        or self._chapter_number(chapter) in restarted
                        else {**chapter, "volume": None}
                    )
                    destination = self._confined_library_path(
                        final_library_path(root, manga, named, self._naming()), root
                    )
                except (UnsafeLibraryPath, ValueError) as exc:
                    warnings.append(f"Chapter {chapter['id']}: {exc}")
                    continue
                desired_owners.setdefault(destination, []).append(chapter["id"])
                candidates.append((manga, chapter, source, destination))
        protection = self.readonly_guard.protection()
        if protection.active:
            # A record that names a book of a read-only library moves nothing.
            candidates = [
                item for item in candidates if not protection.adopted(item[2])
            ]
        snapshot_candidates = list(candidates)

        def root_of(owner: dict[str, Any]) -> Path:
            folder = None if folder_of is None else folder_of(owner["manga_id"])
            return folder or main_root

        if renaming and getattr(self, "_naming_check_shared", True):
            # A template that drops a distinguishing token can send two series
            # into one folder, where their covers and books would mix. That is
            # refused before any file is touched or any duplicate is resolved.
            folder_owners: dict[Path, set[str]] = defaultdict(set)
            entered: set[Path] = set()
            for _manga, chapter, source, destination in candidates:
                folder_owners[destination.parent].add(str(chapter["manga_id"]))
                if source.parent != destination.parent:
                    entered.add(destination.parent)
            shared = [
                f"Naming collision: series {', '.join(sorted(owners))} would "
                f"share the folder {folder}"
                for folder, owners in sorted(folder_owners.items())
                if len(owners) > 1 and folder in entered
            ]
            if shared:
                return self._organization_report(
                    chapters_scanned=chapters_scanned,
                    downloaded_files=downloaded_files,
                    warnings=shared,
                    organization_blocked=True,
                    dry_run=dry_run,
                    proposed_moves=self._proposed_moves(candidates),
                )

        # After a restart a replacement may be durable but not yet retired or
        # normalized. It is not an accidental duplicate of the old release.
        # Its queued worker owns both paths and must recover before maintenance
        # touches either of them; unrelated chapters are still organized.
        downloaded_chapter_ids = {str(item[1]["id"]) for item in candidates}
        pending_replacements = [
            job
            for job in pending_jobs
            if str(job.get("supersedes_chapter_id") or "") in downloaded_chapter_ids
        ]
        replacement_chapters = {
            str(chapter_id)
            for job in pending_replacements
            for chapter_id in (job["chapter_id"], job["supersedes_chapter_id"])
        }
        replacement_paths: set[Path] = set()
        for job in pending_replacements:
            if job.get("planned_path"):
                try:
                    replacement_paths.add(
                        self._recorded_library_path(
                            str(job["planned_path"]), root_of(job)
                        )
                    )
                except (UnsafeLibraryPath, ValueError) as exc:
                    warnings.append(f"Replacement job {job['id']}: {exc}")
        for _manga, chapter, source, destination in candidates:
            if chapter["id"] in replacement_chapters:
                replacement_paths.update((source, destination))
        eligible_candidates = [
            item
            for item in candidates
            if item[1]["id"] not in replacement_chapters
            and item[2] not in replacement_paths
            and item[3] not in replacement_paths
        ]
        replacement_files_deferred = len(candidates) - len(eligible_candidates)
        candidates = eligible_candidates

        # Two sources can describe the same canonical chapter with different
        # volume metadata. Their final filenames then differ even though the
        # library owns duplicate content, so a destination-only collision
        # check never sees them. Resolve the logical chapter first and keep
        # the best measured/source-ranked copy independent of its old name.
        logical_claims: dict[
            tuple[str, str, str],
            list[tuple[dict[str, Any], Path]],
        ] = defaultdict(list)
        for _manga, chapter, source, _destination in candidates:
            if str(chapter.get("release_unit") or "chapter") == "volume":
                continue
            chapter_number = self._chapter_number(chapter)
            if not chapter_number:
                continue
            logical_claims[
                (
                    str(chapter["manga_id"]),
                    str(chapter.get("language") or ""),
                    chapter_number,
                )
            ].append((chapter, source))

        # Nothing is removed until the whole pass is known to be clean: the
        # losers are only collected here, and retired after the last check.
        removals: list[tuple[dict[str, Any], Path, str]] = []
        logical_losers: set[str] = set()
        for number_claims in logical_claims.values():
            for claims in self._interchangeable_chapter_claims(number_claims):
                if len(claims) < 2:
                    continue
                keeper = self._preferred_duplicate_download_keeper(claims)
                if keeper is None:
                    continue
                for chapter, source in claims:
                    if chapter["id"] == keeper["id"]:
                        continue
                    logical_losers.add(str(chapter["id"]))
                    removals.append((chapter, source, str(keeper["id"])))
        if dry_run:
            for _manga, chapter, source, destination in candidates:
                if str(chapter["id"]) in logical_losers:
                    actions.append(
                        self._repair_action(
                            chapter["id"],
                            "duplicate",
                            source,
                            destination,
                            "Another tracked release owns this canonical chapter; review both files before removal.",
                            safe=False,
                        )
                    )
        candidates = [
            item for item in candidates if str(item[1]["id"]) not in logical_losers
        ]

        desired_owners = {}
        for _manga, chapter, _source, destination in candidates:
            desired_owners.setdefault(destination, []).append(chapter["id"])

        # Aligning source numbering using content evidence can leave two downloaded
        # files claiming the same chapter: the copy that already sits at the
        # destination was named under the trusted numbering and stays; the
        # other is the same chapter fetched from a second source, so it is a
        # duplicate the library never needs.
        for destination, owners in desired_owners.items():
            if len(owners) < 2:
                continue
            claims = [
                (chapter, source)
                for _manga, chapter, source, wanted in candidates
                if wanted == destination
            ]
            keeper = self._duplicate_download_keeper(claims, destination)
            if keeper is None:
                warnings.append(
                    "Naming collision for tracked chapters "
                    f"{', '.join(sorted(owners))}: {destination}"
                )
                continue
            for chapter, source in claims:
                if chapter["id"] == keeper["id"]:
                    continue
                removals.append((chapter, source, str(keeper["id"])))
                if dry_run:
                    actions.append(
                        self._repair_action(
                            chapter["id"],
                            "duplicate",
                            source,
                            destination,
                            "Another tracked release claims this destination; review both files before removal.",
                            safe=False,
                        )
                    )
            candidates = [
                item
                for item in candidates
                if item[3] != destination or item[1]["id"] == keeper["id"]
            ]

        # A file that also belongs to a release being kept stays on disk; only
        # the ledger of its duplicate is cleared.
        kept_paths = {source for _manga, _chapter, source, _wanted in candidates}
        retired_paths = {
            source for _chapter, source, _keeper in removals if source not in kept_paths
        }

        # Renumbering a source shifts a whole run of files, so a destination
        # is legitimate when the file sitting there is itself moving away.
        moving_sources = {
            source
            for _manga, _chapter, source, destination in candidates
            if source != destination and source.exists()
        }
        plans: list[LibraryRelocation] = []
        if not warnings:
            for manga, chapter, source, destination in candidates:
                del manga  # the destination already contains the metadata snapshot
                recorded = str(chapter["library_path"])
                expected_digest = self._expected_library_digest(chapter)
                source_exists = source.exists()
                # A duplicate leaves its name before anything moves onto it.
                destination_exists = (
                    destination.exists() and destination not in retired_paths
                )

                if source == destination:
                    if not source_exists:
                        warnings.append(f"Tracked library file is missing: {source}")
                        continue
                    stored_digest = chapter.get("library_sha256")
                    if isinstance(stored_digest, str) and self._valid_sha256(
                        stored_digest
                    ):
                        digest = stored_digest
                    else:
                        try:
                            digest = sha256(source)
                        except OSError as exc:
                            warnings.append(f"Unable to hash {source}: {exc}")
                            continue
                        if expected_digest is not None and digest != expected_digest:
                            warnings.append(
                                "Tracked library hash does not match persisted "
                                f"import evidence: {source}"
                            )
                            continue
                        hashed += 1
                    job_updates = self._job_path_updates_for_relocation(
                        chapter["id"],
                        source,
                        destination,
                        root_of(chapter),
                        jobs=job_paths.get(str(chapter["id"]), []),
                    )
                    if (
                        stored_digest in {None, ""}
                        or recorded != str(destination)
                        or job_updates
                    ):
                        plans.append(
                            LibraryRelocation(
                                manga_id=chapter["manga_id"],
                                chapter_id=chapter["id"],
                                recorded_library_path=recorded,
                                source=source,
                                destination=destination,
                                digest=digest,
                                job_path_updates=job_updates,
                                records_new_hash=stored_digest in {None, ""},
                            )
                        )
                    unchanged += 1
                    continue

                if (
                    source_exists
                    and destination_exists
                    and destination not in moving_sources
                ):
                    warnings.append(
                        "Refusing to overwrite an existing standardized path: "
                        f"{destination} (source: {source})"
                    )
                    continue
                if not source_exists and not destination_exists:
                    warnings.append(f"Tracked library file is missing: {source}")
                    continue

                candidate_path = source if source_exists else destination
                if candidate_path.is_symlink() or not candidate_path.is_file():
                    warnings.append(f"Refusing unsafe library entry: {candidate_path}")
                    continue
                try:
                    actual_digest = sha256(candidate_path)
                except OSError as exc:
                    warnings.append(f"Unable to hash {candidate_path}: {exc}")
                    continue
                if expected_digest is not None and actual_digest != expected_digest:
                    warnings.append(
                        "Tracked library hash does not match persisted import evidence: "
                        f"{candidate_path}"
                    )
                    continue
                if not source_exists and expected_digest is None:
                    warnings.append(
                        "Refusing to adopt a standardized file without persisted "
                        f"identity evidence: {destination}"
                    )
                    continue
                if expected_digest is None:
                    hashed += 1
                try:
                    job_updates = self._job_path_updates_for_relocation(
                        chapter["id"],
                        source,
                        destination,
                        root_of(chapter),
                        jobs=job_paths.get(str(chapter["id"]), []),
                    )
                except UnsafeLibraryPath as exc:
                    warnings.append(f"Chapter {chapter['id']}: {exc}")
                    continue
                plans.append(
                    LibraryRelocation(
                        manga_id=chapter["manga_id"],
                        chapter_id=chapter["id"],
                        recorded_library_path=recorded,
                        source=source,
                        destination=destination,
                        digest=actual_digest,
                        job_path_updates=job_updates,
                        adopt_existing=not source_exists,
                        records_new_hash=expected_digest is None,
                    )
                )

        sidecar_pairs: list[tuple[Path, Path]] = []
        if renaming and not warnings:
            # Artwork moves with its books. Its destinations are checked now,
            # so a collision blocks the rename before any book has moved.
            try:
                sidecar_pairs = self._library_sidecar_pairs(
                    [
                        (plan.source, plan.destination)
                        for plan in plans
                        if plan.source != plan.destination and not plan.adopt_existing
                    ],
                    used_roots,
                )
            except (OSError, UnsafeLibraryPath) as exc:
                warnings.append(f"Artwork collision: {exc}")

        if warnings:
            extra: dict[str, Any] = {}
            if dry_run:
                extra = {
                    "dry_run": True,
                    "proposed_moves": self._proposed_moves(candidates),
                }
            return self._organization_report(
                chapters_scanned=chapters_scanned,
                downloaded_files=downloaded_files,
                unchanged=unchanged,
                hashes_to_record=hashed,
                warnings=warnings,
                organization_blocked=True,
                **extra,
            )

        if dry_run:
            _ordered, cycles = self._relocation_order(plans)
            cyclic_ids = {plan.chapter_id for plan in cycles}
            for plan in plans:
                kind = (
                    "adopt"
                    if plan.adopt_existing
                    else "move"
                    if plan.source != plan.destination
                    else "record_hash"
                )
                actions.append(
                    self._repair_action(
                        plan.chapter_id,
                        kind,
                        plan.source,
                        plan.destination,
                        "Restore the tracked managed path and integrity record."
                        if kind != "move"
                        else "Normalize the filename without replacing existing content.",
                        safe=plan.chapter_id not in cyclic_ids,
                    )
                )
            for source, destination in sidecar_pairs:
                actions.append(
                    self._repair_action(
                        "",
                        "artwork",
                        source,
                        destination,
                        "Move artwork together with its books.",
                        safe=True,
                    )
                )
            paths = {
                path
                for folder in used_roots
                for path in (folder, folder / ".tankarr-library-id")
            }
            for source, destination in sidecar_pairs:
                paths.update((source, destination))
            for _manga, _chapter, source, destination in snapshot_candidates:
                paths.update((source, destination))
            files = []
            for path in sorted(paths):
                try:
                    stat = path.stat(follow_symlinks=False)
                    identity = (
                        stat.st_dev,
                        stat.st_ino,
                        stat.st_mode,
                        stat.st_size,
                        stat.st_mtime_ns,
                        stat.st_ctime_ns,
                    )
                except FileNotFoundError:
                    identity = None
                files.append((str(path), identity))
            snapshot = hashlib.sha256(
                json.dumps(
                    {
                        "root": str(main_root),
                        "revision": self.database.library_revision(),
                        "files": files,
                        "actions": actions,
                        "jobs": [
                            (
                                job["id"],
                                job["chapter_id"],
                                job["status"],
                                job.get("planned_path"),
                            )
                            for job in pending_jobs
                        ],
                        "digests": [
                            (plan.chapter_id, plan.digest, plan.job_path_updates)
                            for plan in plans
                        ],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
            ).hexdigest()
            return self._organization_report(
                dry_run=True,
                actions=actions,
                snapshot=snapshot,
                replacement_files_deferred=replacement_files_deferred,
                chapters_scanned=chapters_scanned,
                downloaded_files=downloaded_files,
                unchanged=unchanged,
                planned_moves=sum(
                    not plan.adopt_existing and plan.source != plan.destination
                    for plan in plans
                ),
                planned_adoptions=sum(plan.adopt_existing for plan in plans),
                planned_duplicate_removals=len(removals),
                hashes_to_record=hashed,
                proposed_moves=self._proposed_moves(candidates),
                series_out_of_reach=len(out_of_reach),
            )

        duplicates_removed = 0
        source_parents: set[Path] = set()
        for chapter, source, keeper_id in removals:
            try:
                self._retire_duplicate_download(
                    chapter, source if source in retired_paths else None
                )
            except Exception as exc:  # noqa: BLE001 - keep the file, report why
                return self._organization_report(
                    chapters_scanned=chapters_scanned,
                    downloaded_files=downloaded_files,
                    duplicates_removed=duplicates_removed,
                    scan_required=bool(duplicates_removed),
                    warnings=[
                        f"Unable to recycle duplicate {source}: "
                        f"{type(exc).__name__}: {exc}"
                    ],
                    organization_blocked=True,
                )
            duplicates_removed += 1
            source_parents.add(source.parent)
            logger.info(
                "Recycled duplicate download %s (%s): chapter %s of %s is kept as %s",
                chapter["id"],
                source,
                chapter.get("chapter"),
                chapter.get("manga_id"),
                keeper_id,
            )

        moved = 0
        adopted = 0
        normalized_records = 0
        hashes_recorded = 0
        moved_pairs: list[tuple[Path, Path]] = []
        execution_warnings: list[str] = []
        ordered, cycles = self._relocation_order(plans)
        for plan in cycles:
            # Two files that want each other's name cannot both move without a
            # temporary name; that is rare and worth a look, not a blocked
            # library: the rest of the pass still runs.
            execution_warnings.append(
                f"Chapter {plan.chapter_id}: destination {plan.destination} is "
                "held by another file that wants this one's name (swap); "
                "left in place"
            )
        blocked_by_failure = False
        for plan in ordered:
            try:
                changed = self._commit_library_relocation(plan)
            except Exception as exc:  # noqa: BLE001 - retain every safe prior move
                execution_warnings.append(
                    f"Chapter {plan.chapter_id}: {type(exc).__name__}: {exc}"
                )
                blocked_by_failure = True
                break
            if plan.adopt_existing:
                adopted += 1
            elif plan.source != plan.destination:
                moved += 1
                source_parents.add(plan.source.parent)
                moved_pairs.append((plan.source, plan.destination))
            elif changed:
                normalized_records += 1
            if plan.records_new_hash:
                hashes_recorded += 1

        if moved_pairs and manga_ids is None:
            # A book's poster and the series cover.jpg follow the files, as
            # they do on a series rename; otherwise a naming template change
            # leaves the artwork behind in the old folder. A series rename
            # moves its own artwork, so its scoped pass leaves it alone.
            try:
                self._move_series_sidecars(
                    self._library_sidecar_pairs(moved_pairs, used_roots)
                )
            except (OSError, UnsafeLibraryPath) as exc:
                execution_warnings.append(f"Unable to move artwork sidecars: {exc}")

        directories_removed = 0
        if source_parents:
            try:
                for folder in used_roots:
                    directories_removed += self._remove_empty_directories(
                        {
                            parent
                            for parent in source_parents
                            if parent.is_relative_to(folder)
                        },
                        folder,
                    )
            except (OSError, UnsafeLibraryPath) as exc:
                execution_warnings.append(
                    f"Unable to remove empty legacy directories: {exc}"
                )

        report = self._organization_report(
            chapters_scanned=chapters_scanned,
            replacement_files_deferred=replacement_files_deferred,
            downloaded_files=downloaded_files,
            moved=moved,
            adopted=adopted,
            unchanged=unchanged,
            normalized_records=normalized_records,
            hashes_recorded=hashes_recorded,
            directories_removed=directories_removed,
            duplicates_removed=duplicates_removed,
            scan_required=bool(moved or adopted or duplicates_removed),
            warnings=execution_warnings,
            organization_blocked=blocked_by_failure,
            series_out_of_reach=len(out_of_reach),
        )
        if (
            manga_ids is None
            and not out_of_reach
            and not dry_run
            and not blocked_by_failure
            and not execution_warnings
        ):
            self.database.save_setting(
                "__library_organization_stamp", self._organization_stamp()
            )
        return report

    @staticmethod
    def _proposed_moves(
        candidates: list[tuple[dict[str, Any], dict[str, Any], Path, Path]],
    ) -> list[dict[str, str]]:
        return [
            {
                "chapter_id": str(chapter["id"]),
                "path": str(source),
                "destination": str(destination),
            }
            for _manga, chapter, source, destination in candidates
            if source != destination
        ]

    def _naming(self) -> NamingTemplates:
        """Templates the library is laid out with.

        Changing ``TANKARR_LIBRARY_*_TEMPLATE`` does not rename anything by
        itself: the library keeps its applied layout until the operator
        reviews a preview and applies it (``rename_library``).
        """

        override = getattr(self, "_naming_override", None)
        if override is not None:
            return override
        return self._applied_naming()

    def _configured_naming(self) -> NamingTemplates:
        return NamingTemplates.from_settings(getattr(self, "settings", None))

    def _applied_naming(self) -> NamingTemplates:
        cached = getattr(self, "_applied_naming_cache", None)
        if cached is not None:
            return cached
        database = getattr(self, "database", None)
        if database is None:
            return self._configured_naming()
        self._applied_naming_cache, self._applied_naming_unsaved = (
            self._configured_naming().applied_layout(database)
        )
        return self._applied_naming_cache

    def _set_applied_naming(self, naming: NamingTemplates) -> None:
        self.database.save_setting(LIBRARY_NAMING_APPLIED_SETTING, naming.stamp)
        self._applied_naming_cache = naming
        self._applied_naming_unsaved = False

    def _organize_with_naming(
        self,
        naming: NamingTemplates,
        root: Path,
        dry_run: bool,
        *,
        rollback: bool = False,
    ) -> dict[str, Any]:
        self._naming_override = naming
        # A rollback restores the previous layout, shared folders included.
        self._naming_check_shared = not rollback
        try:
            return self._organize_library_files(root, dry_run)
        finally:
            self._naming_override = None
            self._naming_check_shared = True

    async def rename_library(self, *, snapshot: str | None = None) -> dict[str, Any]:
        """Preview, or apply, a rename of the library to the configured templates.

        Without ``snapshot`` this changes nothing and returns every proposed
        move (books and artwork) and every collision. With the ``snapshot`` of
        an unchanged, collision-free preview it applies the moves. If any book
        or artwork move fails, every file is moved back under the applied
        templates; nothing is deleted, and the rename can be retried.
        """

        if snapshot is not None:
            self.assert_mutations_allowed()
            if bool(getattr(self.komga, "configured", False)):
                await self.reader.prepare_for_moves()
        async with self._mutation_lock:
            result = await self._finish_import_thread(
                self._rename_library_locked, snapshot
            )
        if snapshot is not None:
            result["komga_scan"] = await self._request_komga_scan(
                bool(result.get("scan_required"))
            )
        return result

    def _rename_library_locked(self, snapshot: str | None) -> dict[str, Any]:
        root = self._library_root()
        configured = self._configured_naming()
        applied = self._applied_naming()
        preview = self._organize_with_naming(configured, root, True)
        preview["naming_change_pending"] = configured != applied
        if snapshot is None:
            return preview
        if configured == applied:
            raise ValueError("The configured naming templates are already applied")
        if not preview.get("snapshot") or preview["snapshot"] != snapshot:
            raise ValueError(
                "Library rename preview is stale; review a new preview before applying."
            )
        if preview["series_out_of_reach"]:
            raise ValueError(
                "A library folder is not available; mount it before renaming the "
                "library. No file was changed."
            )
        if (
            preview.get("organization_blocked")
            or preview.get("deferred")
            or preview.get("planned_duplicate_removals")
            or preview.get("replacement_files_deferred")
            or any(not action["safe"] for action in preview.get("actions") or [])
        ):
            raise ValueError("Library rename needs manual review; no file was changed.")

        result = self._organize_with_naming(configured, root, False)
        if not result.get("organization_blocked") and not result.get("warnings"):
            self._set_applied_naming(configured)
            self.database.save_setting(
                "__library_organization_stamp", self._organization_stamp()
            )
            self.last_library_organization = result
            return result

        # Put every book and its artwork back under the applied templates.
        rollback = self._organize_with_naming(applied, root, False, rollback=True)
        failure = list(result.get("warnings") or ["Library rename failed"])
        if rollback.get("organization_blocked") or rollback.get("warnings"):
            self.last_library_organization = self._organization_report(
                warnings=[
                    "Library rename failed and its automatic rollback is incomplete",
                    *failure,
                    *list(rollback.get("warnings") or []),
                ],
                organization_blocked=True,
            )
            raise LibraryRenameError(
                "Library rename failed and automatic rollback is incomplete; "
                "library mutations are now blocked"
            )
        raise LibraryRenameError(
            f"Library rename failed and was rolled back: {failure[0]}"
        )

    def _organization_stamp(self) -> str:
        revision = ",".join(self.database.library_revision())
        # The applied naming templates are part of the layout being checked.
        naming = self._naming().stamp
        stamp = f"{LIBRARY_NAMING_VERSION}|{__version__}|{revision}"
        return f"{stamp}|{naming}" if naming else stamp

    def _organization_skip(self, root: Path) -> dict[str, Any] | None:
        """Skip the startup walk when the library has not changed since the last one.

        The stamp is the naming rules, this Tankarr version and the library
        revision. Recorded files are only stat'd: a missing file falls through
        to the full pass. Content that already has a stored hash is not hashed
        again on later startups either way.
        """

        if self.database.get_setting("__library_organization_stamp") != (
            self._organization_stamp()
        ):
            return None
        present = 0
        folder_of = self._series_folders() if self.roots.additional() else None
        for chapter in self.database.list_downloaded_chapters():
            recorded = chapter.get("library_path")
            folder = root if folder_of is None else folder_of(chapter["manga_id"])
            if not recorded or folder is None:
                return None
            try:
                path = self._recorded_library_path(str(recorded), folder)
            except (UnsafeLibraryPath, ValueError):
                return None
            if not path.is_file():
                return None
            present += 1
        return self._organization_report(
            chapters_scanned=present,
            downloaded_files=present,
            unchanged=present,
            skipped=True,
        )

    @staticmethod
    def _repair_action(
        chapter_id: str,
        kind: str,
        source: Path,
        destination: Path,
        reason: str,
        *,
        safe: bool,
    ) -> dict[str, Any]:
        identity = json.dumps([chapter_id, kind, str(source), str(destination)])
        return {
            "id": hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24],
            "kind": kind,
            "path": str(source),
            "destination": str(destination),
            "reason": reason,
            "safe": safe,
        }

    @staticmethod
    def _relocation_order(
        plans: list[LibraryRelocation],
    ) -> tuple[list[LibraryRelocation], list[LibraryRelocation]]:
        """Order moves so a destination is free when its plan runs.

        Renumbering shifts a run of files onto each other's names; running the
        plan whose destination is already free first turns that into a simple
        cascade. Returns the runnable order and the plans left in a true cycle
        (a swap), which need a temporary name and are reported instead.
        """

        occupied = {plan.source for plan in plans if plan.source.exists()}
        occupied.update(plan.destination for plan in plans if plan.destination.exists())
        pending = list(plans)
        ordered: list[LibraryRelocation] = []
        progress = True
        while pending and progress:
            progress = False
            waiting: list[LibraryRelocation] = []
            for plan in pending:
                # An adoption records a file already sitting at its
                # destination; nothing moves, so nothing has to be free first.
                moves = plan.source != plan.destination and not plan.adopt_existing
                if moves and plan.destination in occupied:
                    waiting.append(plan)
                    continue
                ordered.append(plan)
                occupied.discard(plan.source)
                occupied.add(plan.destination)
                progress = True
            pending = waiting
        return ordered, pending

    def _commit_library_relocation(self, plan: LibraryRelocation) -> bool:
        self.readonly_guard.protection().refuse_adopted((plan.source, plan.destination))
        if plan.source != plan.destination:
            candidate = plan.destination if plan.adopt_existing else plan.source
            if sha256(candidate) != plan.digest:
                raise RuntimeError(
                    f"Library file changed after preflight validation: {candidate}"
                )
        self.database.record_chapter_library_sha256(
            plan.chapter_id, plan.recorded_library_path, plan.digest
        )
        moved = False
        if plan.source != plan.destination and not plan.adopt_existing:
            plan.destination.parent.mkdir(parents=True, exist_ok=True)
            if plan.destination.exists():
                raise FileExistsError(
                    f"Standardized destination appeared during migration: {plan.destination}"
                )
            publish_without_overwrite(plan.source, plan.destination)
            moved = True
            try:
                self._fsync_directories({plan.source.parent, plan.destination.parent})
            except Exception:
                publish_without_overwrite(plan.destination, plan.source)
                self._fsync_directories({plan.source.parent, plan.destination.parent})
                raise
        try:
            self.database.relocate_chapter_library_file(
                plan.chapter_id,
                plan.recorded_library_path,
                plan.destination,
                plan.digest,
                plan.job_path_updates,
            )
        except Exception:
            if moved and plan.destination.exists() and not plan.source.exists():
                publish_without_overwrite(plan.destination, plan.source)
                self._fsync_directories({plan.source.parent, plan.destination.parent})
            raise
        return plan.recorded_library_path != str(plan.destination) or bool(
            plan.job_path_updates
        )

    def _organize_imported_chapter_locked(self, chapter_id: str, digest: str) -> Path:
        """Normalize a recovered or metadata-renamed import before Komga scans it."""

        chapter = self.database.get_chapter(chapter_id)
        manga = self.database.get_manga(chapter["manga_id"])
        root = self._series_root(manga)
        recorded = chapter.get("library_path")
        if not recorded:
            raise RuntimeError(
                f"Downloaded chapter {chapter_id} has no recorded library path"
            )
        source = self._recorded_library_path(str(recorded), root)
        destination = self._confined_library_path(
            final_library_path(root, manga, chapter, self._naming()), root
        )
        if source == destination and str(recorded) == str(destination):
            return destination
        if not source.exists() or source.is_symlink() or not source.is_file():
            raise FileNotFoundError(f"Imported library file is unavailable: {source}")
        if destination.exists() and destination != source:
            raise FileExistsError(
                f"Refusing to overwrite standardized library file: {destination}"
            )
        self._assert_library_paths_not_shared(manga["id"], {chapter_id}, [destination])
        plan = LibraryRelocation(
            manga_id=manga["id"],
            chapter_id=chapter_id,
            recorded_library_path=str(recorded),
            source=source,
            destination=destination,
            digest=digest,
            job_path_updates=self._job_path_updates_for_relocation(
                chapter_id, source, destination, root
            ),
        )
        self._commit_library_relocation(plan)
        if source.parent != destination.parent:
            self._remove_empty_directories({source.parent}, root)
        return destination

    def _expected_library_digest(self, chapter: dict[str, Any]) -> str | None:
        stored = chapter.get("library_sha256")
        if isinstance(stored, str) and self._valid_sha256(stored):
            return stored
        if stored not in {None, ""}:
            raise UnsafeLibraryPath(
                f"Invalid stored library hash for chapter {chapter['id']}"
            )
        return self.database.chapter_archive_sha256(chapter["id"])

    def _job_path_updates_for_relocation(
        self,
        chapter_id: str,
        source: Path,
        destination: Path,
        root: Path,
        *,
        jobs: list[dict[str, Any]] | None = None,
    ) -> list[tuple[int, str, str]]:
        updates: list[tuple[int, str, str]] = []
        for job in (
            jobs
            if jobs is not None
            else self.database.list_chapter_job_paths(chapter_id)
        ):
            for field in ("planned_path", "result_path"):
                raw_path = job.get(field)
                if not raw_path:
                    continue
                canonical = self._recorded_library_path(str(raw_path), root)
                if canonical == destination:
                    continue
                if canonical == source:
                    updates.append((int(job["id"]), field, str(raw_path)))
                elif field == "result_path" or job["status"] in {
                    "queued",
                    "running",
                    "downloading",
                    "packaging",
                    "importing",
                }:
                    raise UnsafeLibraryPath(
                        f"Download job {job['id']} {field} points to a different "
                        f"library file: {raw_path}"
                    )
        return updates

    @staticmethod
    def _valid_sha256(value: str) -> bool:
        return len(value) == 64 and all(
            character in "0123456789abcdef" for character in value
        )

    def _duplicate_download_keeper(
        self, claims: list[tuple[dict[str, Any], Path]], destination: Path
    ) -> dict[str, Any] | None:
        """The download that keeps a contested library name, or None."""

        volume_claims = all(
            str(chapter.get("release_unit") or "chapter") == "volume"
            for chapter, _source in claims
        )
        if volume_claims:
            identities = {
                (
                    str(chapter.get("manga_id") or ""),
                    str(chapter.get("language") or ""),
                    str(chapter.get("volume") or ""),
                )
                for chapter, _source in claims
            }
            if len(identities) != 1 or not all(next(iter(identities))):
                return None
            # A volume number alone cannot prove two editions interchangeable.
            # Compare every ordered image, ignoring only container metadata.
            if not self._same_verified_content(claims):
                return None

        # Only copies of one chapter can be duplicates of each other. When the
        # claims name different chapters the filename collapsed instead, and
        # deleting the loser would destroy content nothing else holds: report
        # it and leave both alone. An unnumbered claim is never resolved here
        # either, because every unnumbered file wears the same fallback name.
        numbers = {
            str(chapter.get("canonical_chapter") or chapter.get("chapter") or "")
            for chapter, _source in claims
        }
        if not volume_claims and (len(numbers) > 1 or "" in numbers):
            return None
        # The same number in two books may be two different chapters.
        if (
            not volume_claims
            and (
                len(self._claimed_volumes(claims)) > 1
                or self._one_book_is_unnamed(claims)
            )
            and not self._same_verified_content(claims)
        ):
            return None

        settled = [
            chapter
            for chapter, source in claims
            if source == destination and source.exists()
        ]
        if len(settled) == 1:
            return settled[0]
        if settled:
            return None
        return self._preferred_duplicate_download_keeper(claims)

    def _preferred_duplicate_download_keeper(
        self, claims: list[tuple[dict[str, Any], Path]]
    ) -> dict[str, Any] | None:
        """Choose the best present copy of one canonical chapter."""

        present = [(chapter, source) for chapter, source in claims if source.exists()]
        if not present:
            return None
        manga_id = str(present[0][0]["manga_id"])
        demoted = set(self.database.demoted_sources(manga_id))
        quality = self.database.page_quality(manga_id)
        present.sort(
            key=lambda item: self._duplicate_keeper_key(item[0], demoted, quality)
        )
        return present[0][0]

    @staticmethod
    def _duplicate_keeper_key(
        chapter: dict[str, Any],
        demoted: set[str],
        quality: dict[str, dict[str, Any]],
    ) -> tuple[Any, ...]:
        """Order two files of the same chapter: the better one sorts first.

        A demoted source loses. Then the file measured as degraded loses to
        one measured fine, wider pages win (a scan at 1600 px beats the same
        chapter at 800 px), then the source class (a group's own release,
        curated scanlation, official platform, aggregator), then the file
        with more pages, then the older id so the result is stable.
        """

        from tankarr.source_ranking import source_class

        measured = quality.get(str(chapter["id"])) or {}
        verdict = str(measured.get("verdict") or "")
        class_rank = {
            "origin": 0,
            "scan_hq": 1,
            "official": 2,
            "aggregator": 3,
            "unknown": 4,
        }
        klass = source_class(
            provider=chapter.get("provider"),
            source_key=chapter.get("source_key"),
            source_name=chapter.get("source_name"),
        )
        try:
            pages = int(chapter.get("pages") or 0)
        except (TypeError, ValueError):
            pages = 0
        return (
            str(chapter.get("source_key") or "") in demoted,
            verdict == "degraded",
            -int(measured.get("median_width") or 0),
            class_rank.get(klass, 4),
            -pages,
            str(chapter["id"]),
        )

    def _organization_report(self, **updates: Any) -> dict[str, Any]:
        naming = self._naming()
        configured = self._configured_naming()
        result: dict[str, Any] = {
            "naming_change_pending": configured != naming,
            "naming_version": LIBRARY_NAMING_VERSION,
            "naming_format": LIBRARY_NAMING_FORMAT
            if naming.is_default
            else f"{naming.folder}/{naming.file}.cbz",
            "chapters_scanned": 0,
            "downloaded_files": 0,
            "dry_run": False,
            "planned_moves": 0,
            "planned_adoptions": 0,
            "hashes_to_record": 0,
            "moved": 0,
            "adopted": 0,
            "unchanged": 0,
            "normalized_records": 0,
            "hashes_recorded": 0,
            "directories_removed": 0,
            "duplicates_removed": 0,
            "planned_duplicate_removals": 0,
            "scan_required": False,
            "deferred": False,
            "warnings": [],
            "organization_blocked": False,
            "actions": [],
            "snapshot": None,
            # Series in a library folder that is not mounted; left untouched.
            "series_out_of_reach": 0,
        }
        result.update(updates)
        return result
