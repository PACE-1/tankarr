"""Keeping the reader server in step with the library folder.

Scans after an import, the receipts of deletions that the reader still has to
confirm, and the full refresh. The reader's name in these methods is Komga for
historical reasons; ``reader`` returns whichever server is configured.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

from tankarr.archive import sha256
from tankarr.failures import UnsafeLibraryPath
from tankarr.library_roots import reader_key, split_reader_key
from tankarr.rooted_reader import RootedReader
from tankarr.service_common import TRASH_DEBRIS_MARKER, TRASH_DEBRIS_RETRY_SECONDS

# One log name for the whole class, wherever a method lives.
logger = logging.getLogger("tankarr.service")


class ReaderSync:
    """The reader server methods of ``TankarrService``."""

    def _reader_key(self, path: Path, root: Path) -> str:
        return reader_key(self.roots.holding(root), path.relative_to(root).as_posix())

    def _reader_key_location(self, key: str) -> tuple[Path, str]:
        root_id, relative = split_reader_key(key)
        root = (
            self._library_root()
            if root_id is None
            else self._additional_root(self.roots.get(root_id))
        )
        return root, relative

    @property
    def reader(self) -> Any:
        """The reader client, one per library folder once there are several."""

        if bool(getattr(self.komga, "standalone", False)):
            return self.komga
        if not self.roots.additional():
            return self.komga
        return RootedReader(self.komga, self.roots)

    def komga_reconciliation_status(self) -> dict[str, Any]:
        operations = [
            operation
            for operation in self.database.list_deletion_operations()
            if operation.get("state") == "committed"
        ]
        errors = [
            str(operation["komga_last_error"])
            for operation in operations
            if operation.get("komga_last_error")
        ]
        return {
            "configured": bool(getattr(self.komga, "configured", False)),
            "pending_operations": len(operations),
            "pending_paths": sum(
                len(operation.get("library_paths") or []) for operation in operations
            ),
            "attempts": sum(
                int(operation.get("komga_attempts") or 0) for operation in operations
            ),
            "last_error": errors[-1] if errors else None,
            "last_result": self.last_komga_reconciliation,
            "library": self.last_komga_library_alignment,
        }

    def set_komga_refresh_post_scan(
        self, callback: Callable[[], Awaitable[dict[str, Any]]] | None
    ) -> None:
        """Attach the canonical metadata publisher run after a full scan."""

        self._komga_refresh_post_scan = callback

    def reset_komga_refresh_schedule(self) -> None:
        """Restart the periodic interval after configuration changes."""

        self._komga_refresh_completed_monotonic = monotonic()

    def komga_periodic_refresh_due(self, *, now: float | None = None) -> bool:
        if bool(getattr(self.komga, "standalone", False)) or not bool(
            getattr(self.komga, "configured", False)
        ):
            return False
        elapsed = (monotonic() if now is None else now) - (
            self._komga_refresh_completed_monotonic
        )
        return elapsed >= self.settings.komga_refresh_interval_minutes * 60

    def komga_refresh_status(self) -> dict[str, Any]:
        configured = bool(getattr(self.komga, "configured", False)) and not bool(
            getattr(self.komga, "standalone", False)
        )
        interval_seconds = self.settings.komga_refresh_interval_minutes * 60
        age = max(0.0, monotonic() - self._komga_refresh_completed_monotonic)
        return {
            "enabled": configured,
            "interval_minutes": self.settings.komga_refresh_interval_minutes,
            "due": configured and age >= interval_seconds,
            "next_due_in_seconds": (
                max(0, round(interval_seconds - age)) if configured else None
            ),
            "last_result": self.last_komga_refresh,
        }

    async def refresh_komga_library(self, *, reason: str) -> dict[str, Any]:
        """Run one coalesced full scan, then reapply canonical Tankarr metadata."""

        requested_at = monotonic()
        async with self._komga_refresh_lock:
            if (
                self.last_komga_refresh is not None
                and self.last_komga_refresh.get("ready")
                and self._komga_refresh_completed_monotonic >= requested_at
            ):
                return {
                    **self.last_komga_refresh,
                    "coalesced": True,
                    "requested_reason": reason,
                }

            attempted_at = datetime.now(UTC).isoformat()
            if bool(getattr(self.komga, "standalone", False)) or not bool(
                getattr(self.komga, "configured", False)
            ):
                result = {
                    "configured": False,
                    "ready": True,
                    "triggered": False,
                    "refresh_reason": reason,
                    "attempted_at": attempted_at,
                }
                self.last_komga_refresh = result
                return result

            try:
                expected = await asyncio.to_thread(self._tracked_library_relative_paths)
                reader = self.reader
                force_scan = getattr(reader, "force_scan", None)
                if reason == "manual" and callable(force_scan):
                    scan = await force_scan(expected)
                else:
                    scan = await reader.scan(expected)
                result = {
                    "ready": True,
                    **scan,
                    "refresh_reason": reason,
                    "refreshed_at": datetime.now(UTC).isoformat(),
                }
                if self._komga_refresh_post_scan is not None:
                    try:
                        result["metadata_sync"] = await self._komga_refresh_post_scan()
                    except Exception as exc:  # noqa: BLE001 - metadata retries later
                        result["metadata_sync_error"] = f"{type(exc).__name__}: {exc}"[
                            :1000
                        ]
                self._komga_refresh_completed_monotonic = monotonic()
            except Exception as exc:  # noqa: BLE001 - expose and retry when due
                self._komga_refresh_completed_monotonic = monotonic() - (
                    self.settings.komga_refresh_interval_minutes * 60
                )
                result = {
                    "configured": bool(getattr(self.komga, "configured", False)),
                    "ready": False,
                    "triggered": False,
                    "refresh_reason": reason,
                    "attempted_at": attempted_at,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            self.last_komga_refresh = result
            self.last_komga_library_alignment = result
            return result

    async def _purge_stale_komga_trash(
        self, expected: tuple[str, ...]
    ) -> dict[str, Any]:
        def path_exists(key: str) -> bool:
            root, relative = self._reader_key_location(key)
            candidate = Path(relative)
            if candidate.is_absolute() or ".." in candidate.parts:
                return True  # never treat an unsafe path as safely gone
            target = root / candidate
            if target.is_dir():
                # A series directory left behind with nothing inside (or only
                # Tankarr's own hidden .partial leftovers) is not a series;
                # Komga's record for it is debris like any other.
                return any(not entry.name.startswith(".") for entry in target.iterdir())
            return target.exists()

        try:
            result = await self.reader.purge_stale_trash(
                expected, path_exists=path_exists
            )
        except Exception as exc:  # noqa: BLE001 - trash cleanup is best effort
            # Best effort is not the same as unreported: a reader that has no
            # such call, or refuses it, leaves a record for every file ever
            # renamed away, and the shelf fills with entries whose file is
            # gone. Nobody sees that until they open the reader, so say it.
            logger.warning(
                "Could not empty the reader's trash: %s: %s", type(exc).__name__, exc
            )
            return {"purged": False, "error": f"{type(exc).__name__}: {exc}"}
        if result.get("reason"):
            logger.warning("Reader trash was left alone: %s", result["reason"])
        if result.get("purged"):
            logger.info(
                "Emptied Komga trash: %s renamed and %s removed book record(s), "
                "%s series record(s)",
                result.get("renamed_books"),
                result.get("removed_books"),
                result.get("stale_series"),
            )
        return result

    async def reconcile_komga_library(self) -> dict[str, Any]:
        """Audit managed files; legacy reader integrations remain testable."""

        if bool(getattr(self.komga, "standalone", False)):
            alignment = {
                "configured": bool(getattr(self.komga, "configured", False)),
                "reader_independent": True,
                "ready": True,
                "triggered": False,
            }
            self.last_komga_library_alignment = alignment
            return alignment
        try:
            expected = await asyncio.to_thread(self._tracked_library_relative_paths)
            result = await self.reader.ensure_present(expected)
            alignment = {"ready": True, **result}
            if hasattr(self.komga, "purge_stale_trash"):
                # ensure_present proved every tracked file is mounted and
                # imported, so leftover trash is rename/removal debris.
                alignment["trash"] = await self._purge_stale_komga_trash(expected)
        except Exception as exc:  # noqa: BLE001 - expose and retry drift
            alignment = {
                "configured": bool(getattr(self.komga, "configured", False)),
                "ready": False,
                "triggered": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        self.last_komga_library_alignment = alignment
        return alignment

    async def _request_komga_scan(self, requested: bool) -> dict[str, Any]:
        if not requested:
            return {"requested": False, "triggered": False}
        if bool(getattr(self.komga, "standalone", False)):
            return {
                "requested": False,
                "triggered": False,
                "reader_independent": True,
                "reason": "Reader applications scan the shared filesystem independently",
            }
        try:
            return {"requested": True, **await self.reader.scan()}
        except Exception as exc:  # noqa: BLE001 - deletion has already committed
            return {
                "requested": True,
                "triggered": False,
                "error": f"{type(exc).__name__}: {exc}",
            }

    async def _sync_imported_path_with_komga(self, path: Path) -> dict[str, Any]:
        root = self._root_holding(path)
        relative = self._reader_key(self._confined_library_path(path, root), root)
        if bool(getattr(self.komga, "standalone", False)):
            return {
                "configured": False,
                "triggered": False,
                "reader_independent": True,
                "path": relative,
            }
        try:
            reader = self.reader
            sync_imported_path = getattr(reader, "sync_imported_path", None)
            if callable(sync_imported_path):
                result = await sync_imported_path(relative)
            else:
                result = await reader.scan([relative])
            self.last_komga_library_alignment = {
                "ready": True,
                **result,
            }
            return result
        except Exception as exc:  # noqa: BLE001 - the DB-derived audit retries it
            error = f"{type(exc).__name__}: {exc}"
            self.last_komga_library_alignment = {
                "configured": bool(getattr(self.komga, "configured", False)),
                "ready": False,
                "triggered": False,
                "error": error,
            }
            return {
                "configured": bool(getattr(self.komga, "configured", False)),
                "triggered": False,
                "sync_pending": True,
                "error": error,
            }

    async def retry_pending_komga_reconciliation(self) -> dict[str, Any]:
        recovery = self.last_deletion_recovery
        if recovery is not None and recovery.get("recovery_blocked"):
            return {
                "requested": False,
                "triggered": False,
                "reason": "Deletion recovery must complete before Komga cleanup",
            }
        pending = any(
            operation.get("state") == "committed"
            for operation in self.database.list_deletion_operations()
        )
        result = await self._request_komga_reconciliation(pending)
        if (
            TRASH_DEBRIS_MARKER in str(result.get("error") or "")
            and monotonic() - self._trash_debris_purge_at >= TRASH_DEBRIS_RETRY_SECONDS
        ):
            # A rename left records in the trash that the deletion guard may
            # not empty. The library audit may, once it has proven every
            # tracked file present: run it now rather than at the next
            # half-hourly pass, then drain the deletions again.
            self._trash_debris_purge_at = monotonic()
            alignment = await self.reconcile_komga_library()
            if (alignment.get("trash") or {}).get("purged"):
                result = await self._request_komga_reconciliation(True)
        return result

    def _replacement_receipt_path(
        self, operation: dict[str, Any], *, organize: bool
    ) -> Path | None:
        """Verify a replacement ledger before treating an occupied path as valid."""
        identifier = operation.get("replacement_chapter_id")
        expected = operation.get("replacement_sha256")
        if (
            not isinstance(identifier, str)
            or not identifier
            or not isinstance(expected, str)
            or not self._valid_sha256(expected)
            or operation.get("disposition") != "retain"
        ):
            raise UnsafeLibraryPath(
                "Replacement retirement receipt has no valid ledger"
            )
        try:
            chapter = self.database.get_chapter(identifier)
        except KeyError:
            return None
        if not chapter.get("downloaded"):
            # A later explicit deletion may have removed the replacement too.
            # The ordinary absent-path checks still guard that receipt's ack.
            return None
        if chapter.get("library_sha256") != expected or not chapter.get("library_path"):
            raise UnsafeLibraryPath(
                "Replacement book changed before reader reconciliation"
            )
        root = self._series_root(str(chapter["manga_id"]))
        path = self._recorded_library_path(str(chapter["library_path"]), root)
        if not path.is_file() or sha256(path) != expected:
            raise UnsafeLibraryPath(
                "Replacement book bytes differ from the committed ledger"
            )
        if organize:
            path = self._organize_imported_chapter_locked(identifier, expected)
        return path

    async def _reconcile_replacement_receipt(self, operation: dict[str, Any]):
        async with self._mutation_lock:
            path = await self._finish_import_thread(
                lambda: self._replacement_receipt_path(operation, organize=True)
            )
        if path is None:
            return None
        result = await self._sync_imported_path_with_komga(path)
        if (
            result.get("error")
            or result.get("sync_pending")
            or (
                result.get("configured") is False
                and not result.get("reader_independent")
            )
        ):
            raise RuntimeError(
                result.get("error") or "Reader has not accepted the replacement book"
            )
        async with self._mutation_lock:
            after = await self._finish_import_thread(
                lambda: self._replacement_receipt_path(operation, organize=False)
            )
            if after != path:
                raise UnsafeLibraryPath(
                    "Replacement path changed during reader reconciliation"
                )
        return result

    def _deletion_receipt_paths(self, operation: dict[str, Any]) -> list[str]:
        """The validated library-relative paths one deletion receipt names."""

        root = self._operation_root(operation)
        stored_paths = operation.get("library_paths")
        if not isinstance(stored_paths, list) or not stored_paths:
            raise UnsafeLibraryPath(
                "Committed deletion receipt has no authorized library "
                f"paths: {operation['id']}"
            )
        result = []
        for raw in stored_paths:
            if not isinstance(raw, str):
                raise UnsafeLibraryPath(
                    f"Deletion receipt contains a non-string path: {operation['id']}"
                )
            relative = Path(raw)
            if relative.is_absolute() or not relative.parts or ".." in relative.parts:
                raise UnsafeLibraryPath(f"Unsafe path in deletion receipt: {raw}")
            self._confined_deletion_path(root / relative, root)
            result.append(relative.as_posix())
        return result

    def _assert_receipt_books_absent(self, operation: dict[str, Any]) -> None:
        """A deleted book must still be gone, unless the library owns the name."""

        root = self._operation_root(operation)
        restored = [
            raw
            for raw in self._deletion_receipt_paths(operation)
            if Path(raw).suffix.casefold() == ".cbz" and (root / raw).exists()
        ]
        if not restored:
            return
        owned = self.database.owned_library_paths(str(root / raw) for raw in restored)
        for raw in restored:
            if str(root / raw) not in owned:
                raise UnsafeLibraryPath(
                    "A deleted library path was restored before "
                    f"cleanup completed: {raw}"
                )

    async def _request_komga_reconciliation(self, requested: bool) -> dict[str, Any]:
        """Drain committed deletion receipts only after a guarded Komga scan."""

        if not requested:
            return {"requested": False, "triggered": False}
        async with self._komga_reconciliation_lock:
            operations = [
                operation
                for operation in self.database.list_deletion_operations()
                if operation.get("state") == "committed"
            ]
            if not operations:
                result = {
                    "requested": True,
                    "triggered": False,
                    "purged": False,
                    "pending_operations": 0,
                }
                self.last_komga_reconciliation = result
                return result

            failures: dict[str, str] = {}
            operation_ids: list[str] = []
            deletions: list[dict[str, Any]] = []
            replacement_syncs: list[dict[str, Any]] = []
            # One receipt that cannot be verified must not hold back the
            # others: it is kept for the next attempt and the rest go on.
            for operation in operations:
                operation_id = str(operation["id"])
                try:
                    synced = None
                    if (
                        operation.get("replacement_chapter_id") is not None
                        or operation.get("replacement_sha256") is not None
                    ):
                        synced = await self._reconcile_replacement_receipt(operation)
                    if synced is None:
                        self._assert_receipt_books_absent(operation)
                except Exception as exc:  # noqa: BLE001 - deletion already committed
                    failures[operation_id] = f"{type(exc).__name__}: {exc}"
                    continue
                operation_ids.append(operation_id)
                if synced is None:
                    deletions.append(operation)
                else:
                    replacement_syncs.append(synced)
            for operation_id, error in failures.items():
                logger.warning(
                    "Deletion receipt %s cannot be reconciled yet: %s",
                    operation_id,
                    error,
                )
                self.database.record_deletion_reconciliation_failure(
                    [operation_id], error
                )
            unresolved: dict[str, Any] = (
                {
                    "pending_operations": len(failures),
                    "error": "; ".join(dict.fromkeys(failures.values()))[:2000],
                }
                if failures
                else {"pending_operations": 0}
            )
            if not operation_ids:
                result = {
                    "requested": True,
                    "triggered": False,
                    "purged": False,
                    **unresolved,
                }
                self.last_komga_reconciliation = result
                return result
            try:
                if not deletions:
                    for operation_id in operation_ids:
                        self.database.delete_deletion_operation(operation_id)
                    result = {
                        "requested": not bool(getattr(self.komga, "standalone", False)),
                        "triggered": any(
                            item.get("triggered") for item in replacement_syncs
                        ),
                        "purged": False,
                        **unresolved,
                        "completed_operations": len(operation_ids),
                    }
                    self.last_komga_reconciliation = result
                    return result
                # Reader keys: the same relative name can be in two folders.
                located: dict[str, str] = {}
                for operation in deletions:
                    root = self._operation_root(operation)
                    for path in self._deletion_receipt_paths(operation):
                        located[self._reader_key(root / path, root)] = str(root / path)
                unique_relative_paths = tuple(located)
                # A receipt is obsolete once the library owns a book at the
                # name it emptied: the path did not come back, a different
                # book was filed there. Telling the reader to drop it would
                # remove a book that exists, and refusing to drain the queue
                # over it strands every other receipt with it - one stale
                # name kept 582 of them unreconciled for a week.
                owned = self.database.owned_library_paths(
                    located[raw] for raw in unique_relative_paths
                )
                obsolete = {
                    raw for raw in unique_relative_paths if located[raw] in owned
                }
                if obsolete:
                    logger.info(
                        "Deletion receipts name %d path(s) the library owns "
                        "again; reconciling the rest: %s",
                        len(obsolete),
                        ", ".join(sorted(obsolete)[:3]),
                    )
                purgeable = tuple(
                    raw for raw in unique_relative_paths if raw not in obsolete
                )
                deleted_books = tuple(
                    path for path in purgeable if Path(path).suffix.casefold() == ".cbz"
                )

                def deletion_paths_still_absent() -> None:
                    # Only the books are ever reported to the reader, so only
                    # a book coming back can make that report wrong. The
                    # sidecar cover next to a book is written by Tankarr
                    # itself and reappears on its own; letting one hold the
                    # queue stranded 641 receipts behind a .jpg.
                    for raw in deleted_books:
                        current_root, relative = self._reader_key_location(raw)
                        candidate = self._confined_deletion_path(
                            current_root / relative, current_root
                        )
                        if candidate.exists():
                            raise UnsafeLibraryPath(
                                "A deleted library path was restored before "
                                f"cleanup completed: {raw}"
                            )

                reader_independent = bool(getattr(self.komga, "standalone", False))
                legacy_scan_only = not hasattr(self.komga, "reconcile_deleted")
                if reader_independent:
                    deletion_paths_still_absent()
                    reconciliation = {
                        "configured": False,
                        "reader_independent": True,
                        "triggered": False,
                        "purged": False,
                    }
                elif not legacy_scan_only:
                    reconciliation = await self.reader.reconcile_deleted(
                        deleted_books,
                        safety_check=deletion_paths_still_absent,
                    )
                else:
                    # Simple test doubles and legacy clients still exercise the
                    # deletion transaction through the scan-only contract.
                    reconciliation = await self.reader.scan()

                if reconciliation.get("configured") is False and not reader_independent:
                    raise RuntimeError(
                        reconciliation.get("reason")
                        or "Komga is not configured; deletion receipt retained"
                    )
                if reconciliation.get("sync_pending"):
                    raise RuntimeError(
                        reconciliation.get("error")
                        or "Reader deletion synchronization is still pending"
                    )
                for operation_id in operation_ids:
                    self.database.delete_deletion_operation(operation_id)
                if reader_independent:
                    result = {
                        "requested": False,
                        **reconciliation,
                        **unresolved,
                        "completed_operations": len(operation_ids),
                    }
                elif legacy_scan_only:
                    result = {"requested": True, **reconciliation}
                    if failures:
                        result.update(unresolved)
                else:
                    result = {
                        "requested": True,
                        **reconciliation,
                        **unresolved,
                        "completed_operations": len(operation_ids),
                    }
            except Exception as exc:  # noqa: BLE001 - deletion already committed
                error = f"{type(exc).__name__}: {exc}"
                try:
                    self.database.record_deletion_reconciliation_failure(
                        operation_ids, error
                    )
                except Exception as database_error:  # noqa: BLE001
                    error = (
                        f"{error}; unable to persist Komga retry: "
                        f"{type(database_error).__name__}: {database_error}"
                    )
                result = {
                    "requested": True,
                    "triggered": False,
                    "purged": False,
                    "pending_operations": len(operation_ids) + len(failures),
                    "error": "; ".join(dict.fromkeys([error, *failures.values()]))[
                        :2000
                    ],
                }
            self.last_komga_reconciliation = result
            return result
