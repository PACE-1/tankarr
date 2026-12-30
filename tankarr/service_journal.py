"""How library files leave the library without being lost half-way.

Files first move to a quarantine folder with a manifest. Then the database
change commits, and only then the files go to the recycle bin or away. After a
restart the manifest decides whether an unfinished deletion ends or is undone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tankarr.failures import (
    LibraryRootUnavailable,
    LibraryUnavailable,
    UnsafeLibraryPath,
)
from tankarr.service_common import FileQuarantine

logger = logging.getLogger("tankarr.service")


class DeletionJournal:
    """The deletion journal methods of ``TankarrService``."""

    def _stage_library_files(
        self,
        paths: list[Path],
        *,
        disposition: str = "delete",
        untracked: bool = False,
    ) -> FileQuarantine:
        """Move a complete batch aside, rolling it back if any move fails.

        Files of a read-only library never move. Artwork and ``untracked`` books
        are left out of the batch; a claimed book refuses the whole batch.
        """

        if disposition not in {"delete", "retain"}:
            raise ValueError("Invalid deletion disposition")
        protection = self.readonly_guard.protection()
        if protection.active:
            books = [path for path in paths if path.suffix.casefold() == ".cbz"]
            if not untracked:
                protection.refuse_adopted(books)
            paths = [
                path
                for path in paths
                if (
                    not untracked or protection.untracked_allowed(path)
                    if path in books
                    else not protection.owned(path)
                )
            ]
        if not paths:
            return FileQuarantine(None, None, None, [], 0, set())
        root = self._root_holding(paths[0])
        validated = list(
            dict.fromkeys(self._confined_deletion_path(path, root) for path in paths)
        )
        self._preflight_library_file_deletions(validated, root)
        parents = {path.parent for path in validated}
        existing = [path for path in validated if path.exists()]
        quarantine = FileQuarantine(
            operation_id=None,
            directory=None,
            manifest_path=None,
            moved=[],
            missing=len(validated) - len(existing),
            source_parents=parents,
            disposition=disposition,
            checked=True,
        )
        if not os.access(root, os.W_OK | os.X_OK):
            raise PermissionError(f"Library root is not writable: {root}")
        quarantine.operation_id = uuid.uuid4().hex
        quarantine.directory = root / f".tankarr-delete-{quarantine.operation_id}"
        quarantine.directory.mkdir(mode=0o700)
        self._fsync_directories({root})
        quarantine.manifest_path = quarantine.directory / "manifest.json"
        planned = [
            (original, quarantine.directory / f"{index:06d}.quarantined")
            for index, original in enumerate(existing)
        ]
        quarantine.moved = list(planned)
        try:
            # The durable manifest always precedes the first destructive rename.
            self._write_quarantine_manifest(quarantine, "pre-db")
            self.database.create_deletion_operation(
                quarantine.operation_id,
                quarantine.manifest_path,
                (str(path.relative_to(root)) for path in validated),
                disposition=disposition,
            )
            quarantine.moved = []
            for original, staged in planned:
                try:
                    os.replace(original, staged)
                except FileNotFoundError:
                    quarantine.missing += 1
                    continue
                quarantine.moved.append((original, staged))
            self._fsync_directories(
                {quarantine.directory, *(path.parent for path, _ in planned)}
            )
            # Compact the journal after all renames. A crash before this write is
            # still recoverable because rollback tolerates untouched originals.
            self._write_quarantine_manifest(quarantine, "pre-db")
        except Exception as move_error:
            try:
                self._rollback_file_quarantine(quarantine)
            except Exception as rollback_error:  # noqa: BLE001 - preserve residue
                raise RuntimeError(
                    "Unable to stage library deletion and rollback was incomplete: "
                    f"{rollback_error}"
                ) from move_error
            raise
        return quarantine

    def _write_quarantine_manifest(
        self, quarantine: FileQuarantine, state: str
    ) -> None:
        if (
            quarantine.operation_id is None
            or quarantine.directory is None
            or quarantine.manifest_path is None
        ):
            return
        root = self._root_holding(quarantine.directory)
        payload = {
            "version": 1,
            "operation_id": quarantine.operation_id,
            "state": state,
            "missing": quarantine.missing,
            "disposition": quarantine.disposition,
            "retired_at": quarantine.retired_at,
            "checked": quarantine.checked,
            "files": [
                {
                    "original": str(original.relative_to(root)),
                    "staged": staged.name,
                }
                for original, staged in quarantine.moved
            ],
        }
        temporary = quarantine.directory / "manifest.json.tmp"
        if quarantine.directory.is_symlink() or quarantine.directory.parent != root:
            raise UnsafeLibraryPath("Unsafe quarantine directory")
        if temporary.is_symlink() or (temporary.exists() and not temporary.is_file()):
            raise UnsafeLibraryPath("Unsafe temporary deletion manifest")
        temporary.unlink(missing_ok=True)
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, quarantine.manifest_path)
        directory_fd = os.open(quarantine.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _handle_deletion_database_exception(
        self, quarantine: FileQuarantine, database_error: Exception
    ) -> None:
        """Resolve filesystem state only when the DB journal proves it is safe."""

        if quarantine.operation_id is None:
            return
        try:
            operation = self.database.get_deletion_operation(quarantine.operation_id)
        except Exception as state_error:  # noqa: BLE001 - ambiguity is fail-closed
            message = (
                "Unable to determine deletion transaction state; quarantine was "
                f"left untouched: {type(state_error).__name__}: {state_error}"
            )
            self._persist_ambiguous_quarantine(quarantine, message)
            self._mark_recovery_blocked(message)
            raise RuntimeError(message) from database_error
        if operation is None:
            message = (
                "Deletion transaction state is missing; quarantine was left "
                "untouched for recovery"
            )
            self._persist_ambiguous_quarantine(quarantine, message)
            self._mark_recovery_blocked(message)
            raise RuntimeError(message) from database_error

        state = str(operation.get("state") or "")
        if state == "prepared":
            self._rollback_file_quarantine(quarantine)
            return
        if state == "committed":
            message = (
                "Deletion transaction committed but its caller failed; quarantine "
                "was retained for startup recovery"
            )
            self._mark_recovery_blocked(message)
            raise RuntimeError(message) from database_error

        message = (
            f"Unknown deletion transaction state {state!r}; quarantine was left "
            "untouched for recovery"
        )
        self._persist_ambiguous_quarantine(quarantine, message)
        self._mark_recovery_blocked(message)
        raise RuntimeError(message) from database_error

    def _persist_ambiguous_quarantine(
        self, quarantine: FileQuarantine, message: str
    ) -> None:
        if quarantine.directory is None:
            return
        try:
            root = self._root_holding(quarantine.directory)
            if (
                quarantine.directory.parent != root
                or quarantine.directory.is_symlink()
                or not quarantine.directory.is_dir()
            ):
                raise UnsafeLibraryPath(
                    f"Unsafe quarantine directory: {quarantine.directory}"
                )
            marker = quarantine.directory / "AMBIGUOUS"
            try:
                with marker.open("x", encoding="utf-8") as handle:
                    handle.write(f"{message}\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except FileExistsError:
                if marker.is_symlink() or not marker.is_file():
                    raise UnsafeLibraryPath(f"Unsafe ambiguity marker: {marker}")
            self._fsync_directories({quarantine.directory})
        except Exception as exc:  # noqa: BLE001 - best-effort durable fail-closed mark
            self._mark_recovery_blocked(
                "Unable to persist ambiguous quarantine marker: "
                f"{type(exc).__name__}: {exc}"
            )

    def _rollback_file_quarantine(self, quarantine: FileQuarantine) -> None:
        if quarantine.directory is None:
            return
        errors: list[str] = []
        for original, staged in reversed(quarantine.moved):
            staged_exists = staged.exists()
            original_exists = original.exists()
            if staged_exists and original_exists:
                errors.append(
                    f"Cannot restore {staged}: destination already exists: {original}"
                )
                continue
            if not staged_exists and not original_exists:
                errors.append(
                    "Cannot prove rollback state because both paths are missing: "
                    f"{original}, {staged}"
                )
                continue
            if not staged_exists:
                # Either this entry had not been renamed when the process died,
                # or rollback had already restored it before a crash.
                continue
            try:
                os.replace(staged, original)
            except OSError as exc:
                errors.append(f"{staged} -> {original}: {exc}")
        try:
            self._fsync_directories(
                {
                    quarantine.directory,
                    *(original.parent for original, _ in quarantine.moved),
                }
            )
        except OSError as exc:
            errors.append(f"Unable to sync rollback directories: {exc}")
        if errors:
            message = "; ".join(errors)
            self._mark_recovery_blocked(message)
            raise RuntimeError(message)

        temporary = quarantine.directory / "manifest.json.tmp"
        allowed_journal_files = {temporary}
        if quarantine.manifest_path is not None:
            allowed_journal_files.add(quarantine.manifest_path)
        try:
            unexpected = [
                entry
                for entry in quarantine.directory.iterdir()
                if entry not in allowed_journal_files
            ]
        except FileNotFoundError:
            unexpected = []
        if unexpected:
            message = (
                "Refusing to discard quarantine journal with unexpected entries: "
                + ", ".join(str(path) for path in unexpected)
            )
            self._mark_recovery_blocked(message)
            raise RuntimeError(message)
        for journal_file in (temporary, quarantine.manifest_path):
            if journal_file is None:
                continue
            try:
                journal_file.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                errors.append(f"{journal_file}: {exc}")
        if errors:
            message = "; ".join(errors)
            self._mark_recovery_blocked(message)
            raise RuntimeError(message)

        try:
            quarantine.directory.rmdir()
            self._fsync_directories({quarantine.directory.parent})
        except FileNotFoundError:
            pass
        except OSError as exc:
            message = f"{quarantine.directory}: {exc}"
            self._mark_recovery_blocked(message)
            raise RuntimeError(message) from exc
        if quarantine.operation_id is not None:
            self.database.delete_deletion_operation(quarantine.operation_id)

    def _commit_file_quarantine(
        self, quarantine: FileQuarantine, *, purge_retained: bool = False
    ) -> dict[str, Any]:
        if quarantine.directory is None:
            return {
                "files_deleted": 0,
                "files_missing": quarantine.missing,
                "directories_removed": 0,
                "quarantine_files_remaining": 0,
                "quarantine_path": None,
                "cleanup_errors": [],
                "cleanup_warning": None,
            }

        cleanup_errors: list[str] = []
        files_deleted = 0
        files_missing = quarantine.missing
        if quarantine.disposition == "retain" and quarantine.retired_at is None:
            quarantine.retired_at = datetime.now(UTC).isoformat()
        try:
            for _, staged in quarantine.moved:
                if staged.is_symlink() or (staged.exists() and not staged.is_file()):
                    raise UnsafeLibraryPath("Unsafe staged deletion artifact")
            self._write_quarantine_manifest(quarantine, "committed")
        except Exception as exc:  # noqa: BLE001 - DB mutation is already committed
            cleanup_errors.append(
                f"Unable to commit quarantine manifest: {type(exc).__name__}: {exc}"
            )
        if cleanup_errors:
            remaining = sum(1 for _, staged in quarantine.moved if staged.exists())
            warning = (
                "Quarantine cleanup is incomplete; startup recovery will retry it."
            )
            if not purge_retained:
                self._mark_recovery_blocked(f"{warning} {'; '.join(cleanup_errors)}")
            return {
                "files_deleted": 0,
                "files_missing": files_missing,
                "directories_removed": 0,
                "quarantine_files_remaining": remaining,
                "quarantine_path": str(quarantine.directory),
                "cleanup_errors": cleanup_errors,
                "cleanup_warning": warning,
            }

        if quarantine.disposition == "retain" and not purge_retained:
            return {
                "files_deleted": 0,
                "files_retired": sum(
                    staged.is_file() for _, staged in quarantine.moved
                ),
                "files_missing": files_missing,
                "directories_removed": 0,
                # Retained files are completed work, not incomplete cleanup.
                "quarantine_files_remaining": 0,
                "quarantine_path": str(quarantine.directory),
                "cleanup_errors": [],
                "cleanup_warning": None,
            }

        protection = self.readonly_guard.protection()
        for _, staged in quarantine.moved:
            if staged.is_symlink() or (staged.exists() and not staged.is_file()):
                cleanup_errors.append(
                    f"Refusing unexpected quarantine entry type: {staged}"
                )
                continue
            if protection.adopted(staged):
                cleanup_errors.append(
                    f"Refusing to delete a file of a read-only library: {staged}"
                )
                continue
            try:
                staged.unlink()
                files_deleted += 1
            except FileNotFoundError:
                files_missing += 1
            except OSError as exc:
                cleanup_errors.append(f"{staged}: {exc}")

        try:
            self._fsync_directories({quarantine.directory})
        except OSError as exc:
            cleanup_errors.append(f"Unable to sync quarantine cleanup: {exc}")
        try:
            directories_removed = self._remove_empty_directories(
                quarantine.source_parents, self._root_holding(quarantine.directory)
            )
        except (OSError, UnsafeLibraryPath, LibraryUnavailable) as exc:
            directories_removed = 0
            cleanup_errors.append(f"Unable to clean empty library directories: {exc}")

        remaining = sum(1 for _, staged in quarantine.moved if staged.exists())
        if remaining == 0:
            temporary = quarantine.directory / "manifest.json.tmp"
            unexpected = []
            try:
                unexpected = [
                    entry
                    for entry in quarantine.directory.iterdir()
                    if entry not in {quarantine.manifest_path, temporary}
                ]
            except OSError as exc:
                cleanup_errors.append(f"Unable to inspect quarantine directory: {exc}")
            if unexpected:
                cleanup_errors.append(
                    "Refusing to remove quarantine containing unexpected entries: "
                    + ", ".join(str(path) for path in unexpected)
                )
            elif not cleanup_errors:
                journal_removed = False
                try:
                    temporary.unlink(missing_ok=True)
                    if quarantine.manifest_path is not None:
                        quarantine.manifest_path.unlink(missing_ok=True)
                    journal_removed = True
                    quarantine.directory.rmdir()
                    self._fsync_directories({quarantine.directory.parent})
                except OSError as exc:
                    cleanup_errors.append(
                        f"Unable to remove completed quarantine journal: {exc}"
                    )
                    if journal_removed and quarantine.directory.exists():
                        try:
                            self._write_quarantine_manifest(quarantine, "committed")
                        except Exception as journal_error:  # noqa: BLE001
                            cleanup_errors.append(
                                "Unable to restore committed quarantine manifest: "
                                f"{journal_error}"
                            )

        remaining = sum(1 for _, staged in quarantine.moved if staged.exists())
        quarantine_exists = quarantine.directory.exists()
        warning = None
        if remaining or cleanup_errors:
            warning = (
                "Quarantine cleanup is incomplete; startup recovery will retry it."
            )
        result = {
            "files_deleted": files_deleted,
            "files_missing": files_missing,
            "directories_removed": directories_removed,
            "quarantine_files_remaining": remaining,
            "quarantine_path": (
                str(quarantine.directory) if quarantine_exists else None
            ),
            "cleanup_errors": cleanup_errors,
            "cleanup_warning": warning,
        }
        if warning is not None and not purge_retained:
            details = "; ".join(cleanup_errors) or (
                f"{remaining} quarantined file(s) remain"
            )
            self._mark_recovery_blocked(f"{warning} {details}")
        return result

    @staticmethod
    def _fsync_directories(directories: set[Path]) -> None:
        for directory in sorted(directories, key=str):
            try:
                descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                continue
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    async def recover_file_quarantines(self) -> dict[str, Any]:
        """Finish or roll back crash-interrupted library deletions."""

        async with self._mutation_lock:
            result = await self._finish_import_thread(
                self._recover_file_quarantines_locked
            )
        if not result["library_available"]:
            return result

        pending_reconciliation = any(
            operation.get("state") == "committed"
            for operation in self.database.list_deletion_operations()
        )
        if pending_reconciliation and not result["warnings"]:
            result["komga_scan"] = await self._request_komga_reconciliation(True)
        else:
            result["komga_scan"] = await self._request_komga_scan(
                result["scan_required"]
            )
        self.last_deletion_recovery = result
        return result

    async def recover_returned_folders(self) -> bool:
        """Check the deletions of a library folder that was away at startup."""

        returned = [
            root
            for root in await asyncio.to_thread(self.roots.additional)
            if root.id in self._roots_awaiting_recovery
            and await asyncio.to_thread(self.roots.available, root)
        ]
        if not returned:
            return False
        await self.recover_file_quarantines()
        return True

    def _recover_file_quarantines_locked(self) -> dict[str, Any]:
        try:
            root = self._library_root()
        except LibraryUnavailable as exc:
            result: dict[str, Any] = {
                "library_available": False,
                "rolled_back": 0,
                "purged": 0,
                "files_deleted": 0,
                "warnings": [str(exc)],
                "scan_required": False,
                "recovery_blocked": True,
            }
            self.last_deletion_recovery = result
            return result

        roots = [root]
        awaiting: dict[str, Path] = {}
        for additional in self.roots.additional():
            try:
                roots.append(self.roots.resolve(additional))
            except LibraryRootUnavailable:
                awaiting[additional.id] = additional.path
        self._roots_awaiting_recovery = set(awaiting)
        rolled_back = 0
        purged = 0
        files_deleted = 0
        warnings: list[str] = []
        scan_required = False
        discovered_ids: set[str] = set()
        for directory in (
            item
            for folder in roots
            for item in sorted(folder.glob(".tankarr-delete-*"), key=str)
        ):
            root = directory.parent
            if directory.is_symlink() or not directory.is_dir():
                warnings.append(f"Unsafe deletion quarantine ignored: {directory}")
                continue
            directory_operation_id = directory.name.removeprefix(".tankarr-delete-")
            if len(directory_operation_id) != 32 or any(
                character not in "0123456789abcdef"
                for character in directory_operation_id
            ):
                warnings.append(f"Malformed deletion quarantine ignored: {directory}")
                continue
            manifest_path = directory / "manifest.json"
            if not manifest_path.exists():
                try:
                    entries = list(directory.iterdir())
                    if entries:
                        warnings.append(
                            "Deletion quarantine has no manifest and is not "
                            f"empty: {directory}"
                        )
                    else:
                        directory.rmdir()
                        self._fsync_directories({root})
                except OSError as exc:
                    warnings.append(
                        f"Unable to reconcile manifestless quarantine "
                        f"{directory}: {exc}"
                    )
                continue
            try:
                quarantine, manifest_state = self._load_quarantine_manifest(
                    directory, root
                )
                assert quarantine.operation_id is not None
                discovered_ids.add(quarantine.operation_id)
                operation = self.database.get_deletion_operation(
                    quarantine.operation_id
                )
                if (
                    operation is not None
                    and Path(str(operation["manifest_path"])) != manifest_path
                ):
                    raise UnsafeLibraryPath(
                        "Deletion operation manifest path does not match its journal"
                    )
                operation_state = (
                    str(operation["state"]) if operation is not None else None
                )
                if operation is not None and (
                    operation.get("disposition", "delete") != quarantine.disposition
                ):
                    raise RuntimeError("Deletion disposition differs from its journal")
                if operation_state not in {None, "prepared", "committed"}:
                    raise RuntimeError(
                        f"Unknown deletion operation state: {operation_state}"
                    )

                ambiguity_marker = directory / "AMBIGUOUS"
                if ambiguity_marker.is_symlink() or ambiguity_marker.exists():
                    if ambiguity_marker.is_symlink() or not ambiguity_marker.is_file():
                        raise UnsafeLibraryPath(
                            f"Unsafe ambiguity marker: {ambiguity_marker}"
                        )
                    if operation_state is None:
                        warnings.append(
                            "Deletion quarantine has an unresolved ambiguous "
                            f"database state: {directory}"
                        )
                        continue
                    ambiguity_marker.unlink()
                    self._fsync_directories({directory})

                committed = operation_state == "committed" or (
                    operation_state is None and manifest_state == "committed"
                )
                if committed:
                    if quarantine.disposition == "delete" or operation is not None:
                        scan_required = scan_required or bool(quarantine.moved)
                    if (
                        quarantine.disposition == "retain"
                        and manifest_state == "committed"
                    ):
                        continue
                    cleanup = self._commit_file_quarantine(quarantine)
                    files_deleted += int(cleanup["files_deleted"])
                    if cleanup["cleanup_errors"]:
                        warnings.extend(cleanup["cleanup_errors"])
                    if (
                        cleanup["quarantine_files_remaining"]
                        or cleanup["cleanup_errors"]
                    ):
                        warnings.append(
                            "Committed quarantine cleanup remains incomplete: "
                            f"{directory}"
                        )
                    elif quarantine.disposition == "delete":
                        purged += 1
                else:
                    self._rollback_file_quarantine(quarantine)
                    rolled_back += 1
            except Exception as exc:  # noqa: BLE001 - leave invalid journal intact
                warnings.append(
                    f"Unable to recover deletion quarantine {directory}: "
                    f"{type(exc).__name__}: {exc}"
                )

        # A journal is removed before its DB operation during normal cleanup.
        # Clear rows left behind by a crash only when no staged artifact remains.
        for operation in self.database.list_deletion_operations():
            operation_id = str(operation["id"])
            if operation_id in discovered_ids:
                continue
            journal = Path(str(operation["manifest_path"])).parent.parent
            if journal in awaiting.values():
                # Its folder is not there: neither finished nor lost.
                continue
            root = journal if journal in roots else roots[0]
            expected_directory = root / f".tankarr-delete-{operation_id}"
            expected_manifest = expected_directory / "manifest.json"
            if Path(str(operation["manifest_path"])) != expected_manifest:
                warnings.append(
                    "Refusing deletion operation with an unexpected manifest path: "
                    f"{operation_id}"
                )
                continue
            if operation.get("state") == "committed":
                # The filesystem journal is complete. Keep this durable row
                # as the Komga deletion receipt until reconciliation succeeds.
                continue
            try:
                if expected_directory.is_symlink():
                    raise UnsafeLibraryPath(
                        f"Refusing symlinked quarantine: {expected_directory}"
                    )
                if expected_directory.exists():
                    entries = list(expected_directory.iterdir())
                    if entries:
                        raise RuntimeError(
                            "manifest is missing but quarantine is not empty"
                        )
                    expected_directory.rmdir()
                    self._fsync_directories({root})
                self.database.delete_deletion_operation(operation_id)
            except Exception as exc:  # noqa: BLE001 - retain ambiguous operation
                warnings.append(
                    f"Unable to reconcile deletion operation {operation_id}: "
                    f"{type(exc).__name__}: {exc}"
                )

        result = {
            "library_available": True,
            "rolled_back": rolled_back,
            "purged": purged,
            "files_deleted": files_deleted,
            "warnings": warnings,
            "scan_required": scan_required,
            "recovery_blocked": bool(warnings),
        }
        self.last_deletion_recovery = result
        return result

    def _load_quarantine_manifest(
        self, directory: Path, root: Path
    ) -> tuple[FileQuarantine, str]:
        if directory.is_symlink() or directory.parent != root:
            raise UnsafeLibraryPath(f"Unsafe deletion quarantine: {directory}")
        manifest_path = directory / "manifest.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise UnsafeLibraryPath(f"Unsafe deletion manifest: {manifest_path}")
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Unable to read deletion manifest: {exc}") from exc
        if payload.get("version") != 1:
            raise RuntimeError("Unsupported deletion manifest version")
        operation_id = str(payload.get("operation_id") or "")
        if (
            len(operation_id) != 32
            or any(character not in "0123456789abcdef" for character in operation_id)
            or directory.name != f".tankarr-delete-{operation_id}"
        ):
            raise UnsafeLibraryPath("Invalid deletion operation identifier")
        state = str(payload.get("state") or "")
        if state not in {"pre-db", "committed"}:
            raise RuntimeError(f"Invalid deletion manifest state: {state}")
        disposition = payload.get("disposition", "delete")
        if disposition not in {"delete", "retain"}:
            raise RuntimeError("Invalid deletion manifest disposition")
        retired_at = payload.get("retired_at")
        if retired_at is not None:
            try:
                retired = datetime.fromisoformat(retired_at)
                if retired.utcoffset() is None:
                    raise ValueError("Timezone is required")
            except (TypeError, ValueError) as exc:
                raise RuntimeError("Invalid recycle bin retirement timestamp") from exc
        elif disposition == "retain" and state == "committed":
            raise RuntimeError(
                "Committed recycle bin entry has no retirement timestamp"
            )
        missing = payload.get("missing", 0)
        if not isinstance(missing, int) or isinstance(missing, bool) or missing < 0:
            raise RuntimeError("Invalid deletion manifest missing-file count")
        files = payload.get("files")
        if not isinstance(files, list):
            raise RuntimeError("Invalid deletion manifest file list")

        moved: list[tuple[Path, Path]] = []
        originals: set[Path] = set()
        staged_paths: set[Path] = set()
        for entry in files:
            if not isinstance(entry, dict):
                raise RuntimeError("Invalid deletion manifest entry")
            relative = Path(str(entry.get("original") or ""))
            staged_name = str(entry.get("staged") or "")
            if (
                relative.is_absolute()
                or not relative.parts
                or ".." in relative.parts
                or Path(staged_name).name != staged_name
                or not staged_name.endswith(".quarantined")
            ):
                raise UnsafeLibraryPath("Unsafe path in deletion manifest")
            original = self._confined_deletion_path(root / relative, root)
            staged = directory / staged_name
            if staged.is_symlink() or (staged.exists() and not staged.is_file()):
                raise UnsafeLibraryPath(f"Unsafe staged deletion artifact: {staged}")
            if original in originals or staged in staged_paths:
                raise RuntimeError("Duplicate path in deletion manifest")
            originals.add(original)
            staged_paths.add(staged)
            moved.append((original, staged))
        return (
            FileQuarantine(
                operation_id,
                directory,
                manifest_path,
                moved,
                missing,
                {original.parent for original, _ in moved},
                disposition,
                retired_at,
                payload.get("checked") is True,
            ),
            state,
        )

    async def purge_recycle_bin(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Expire only proven, committed retirements; leave reader receipts intact."""

        current = now or datetime.now(UTC)
        if current.utcoffset() is None:
            raise ValueError("Recycle bin expiry requires a timezone")
        retention = timedelta(days=self.settings.recycle_bin_retention_days)
        result: dict[str, Any] = {"files_deleted": 0, "purged": 0, "errors": []}
        async with self._mutation_lock:
            await self._finish_import_thread(
                self._purge_recycle_bin_locked, current, retention, result
            )
        return result

    def _purge_recycle_bin_locked(
        self, current: datetime, retention: timedelta, result: dict[str, Any]
    ) -> None:
        self.assert_mutations_allowed()
        protection = self.readonly_guard.protection()
        for directory in (
            item
            for root in self._library_roots()
            for item in sorted(root.glob(".tankarr-delete-*"), key=str)
        ):
            root = directory.parent
            try:
                if (directory / "AMBIGUOUS").exists() or (
                    directory / "AMBIGUOUS"
                ).is_symlink():
                    continue
                quarantine, state = self._load_quarantine_manifest(directory, root)
                if quarantine.disposition != "retain" or state != "committed":
                    continue
                operation = self.database.get_deletion_operation(
                    str(quarantine.operation_id)
                )
                if operation is not None and (
                    operation["state"] != "committed"
                    or operation.get("disposition") != "retain"
                    or Path(operation["manifest_path"]) != quarantine.manifest_path
                ):
                    continue
                assert quarantine.retired_at is not None
                retired = datetime.fromisoformat(quarantine.retired_at)
                if current < retired + retention:
                    continue
                permitted = {
                    quarantine.manifest_path,
                    directory / "manifest.json.tmp",
                    *(staged for _, staged in quarantine.moved),
                }
                if any(entry not in permitted for entry in directory.iterdir()):
                    raise UnsafeLibraryPath("Unexpected file in recycle bin entry")
                if any(
                    protection.adopted(staged)
                    or (not quarantine.checked and protection.owned(staged))
                    for _, staged in quarantine.moved
                ):
                    # An older version put files of a read-only library here.
                    # Only the operator can say what should happen to them.
                    logger.warning(
                        "Recycle bin entry %s holds files of a read-only library "
                        "and is kept",
                        directory,
                    )
                    continue
                cleanup = self._commit_file_quarantine(quarantine, purge_retained=True)
                result["files_deleted"] += cleanup["files_deleted"]
                result["errors"].extend(cleanup["cleanup_errors"])
                if (
                    not cleanup["cleanup_errors"]
                    and not cleanup["quarantine_files_remaining"]
                ):
                    result["purged"] += 1
            except Exception as exc:  # noqa: BLE001 - preserve unproven artifacts
                result["errors"].append(
                    f"Recycle bin entry could not be purged: {type(exc).__name__}: {exc}"
                )

    @staticmethod
    def _preflight_library_file_deletions(paths: list[Path], root: Path) -> None:
        """Check every existing file can be unlinked before deleting the first one."""

        for path in paths:
            if not path.exists():
                continue
            current = path.parent
            while True:
                required = os.X_OK | (os.W_OK if current == path.parent else 0)
                if not current.exists() or not os.access(current, required):
                    raise PermissionError(
                        f"Library directory is not writable/searchable: {current}"
                    )
                if current == root:
                    break
                current = current.parent

    def _remove_empty_directories(self, parents: set[Path], root: Path) -> int:
        removed = 0
        protection = self.readonly_guard.protection()
        for initial in sorted(parents, key=lambda path: len(path.parts), reverse=True):
            current = initial
            while current != root:
                try:
                    current.resolve(strict=False).relative_to(root)
                except ValueError as exc:
                    raise UnsafeLibraryPath(
                        f"Refusing directory cleanup outside library root: {current}"
                    ) from exc
                if protection.is_root(current):
                    break
                try:
                    current.rmdir()
                except FileNotFoundError:
                    pass
                except OSError:
                    break
                else:
                    removed += 1
                current = current.parent
        return removed
