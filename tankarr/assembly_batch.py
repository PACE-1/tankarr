"""Reviewed series assembly and opt-in, bounded background assembly."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import zipfile
from collections.abc import Callable
from time import monotonic
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from tankarr.assemble import AssemblyConflict, BookAssembler
from tankarr.redaction import redact_secrets
from tankarr.series_units import load_series_units
from tankarr.service import (
    ExternalImportConflict,
    LibraryUnavailable,
    LocalImportConflict,
    RecoveryBlocked,
    UnsafeLibraryPath,
)

logger = logging.getLogger(__name__)

# A book that failed waits before the next automatic attempt, twice as long
# after each further failure.
RETRY_SECONDS = 3600
MAX_RETRY_SECONDS = 24 * 3600
# Every attempt reads whole chapter files, so failures are bounded as well.
MAX_FAILURES_PER_PASS = 20


def _failure(manga_id: str, volume: str, exc: Exception) -> str:
    """The reason one book failed; whatever it is, the other books go on."""

    expected = (ValueError, OSError, zipfile.BadZipFile)
    conflicts = (ExternalImportConflict, LocalImportConflict)
    blocked = (LibraryUnavailable, RecoveryBlocked)
    if isinstance(exc, (*expected, *conflicts, *blocked)):
        return str(exc)
    logger.error("Book %s of %s failed to assemble", volume, manga_id, exc_info=exc)
    return redact_secrets(f"{type(exc).__name__}: {exc}")


class BookAssemblyBatch:
    def __init__(
        self, assembler: BookAssembler, *, busy: Callable[[], bool] | None = None
    ):
        self.assembler = assembler
        self.database = assembler.database
        self.service = assembler.service
        self.busy = busy or (lambda: False)
        self._key = secrets.token_bytes(32)
        # (series, volume) -> failures in a row and the time of the next attempt.
        self._failures: dict[tuple[str, str], tuple[int, float]] = {}

    def _sign(self, plan: dict[str, Any]) -> str:
        return hmac.new(
            self._key,
            json.dumps(plan, sort_keys=True, separators=(",", ":")).encode(),
            hashlib.sha256,
        ).hexdigest()

    def _busy(self) -> bool:
        if self.busy():
            return True
        with self.database.connect() as connection:
            return bool(
                connection.execute(
                    "SELECT 1 FROM download_job WHERE status='importing' LIMIT 1"
                ).fetchone()
                or connection.execute(
                    "SELECT 1 FROM torrent_download WHERE status='importing' LIMIT 1"
                ).fetchone()
            )

    def preview(self, manga_id: str) -> dict[str, Any]:
        groups = load_series_units(self.database, manga_id)
        books, errors = [], []
        for group in groups["books"]:
            if not group["can_assemble"]:
                continue
            try:
                books.append(self.assembler.preview(manga_id, group["volume"]))
            except (LibraryUnavailable, RecoveryBlocked):
                raise
            except Exception as exc:  # noqa: BLE001 - reported for this book only
                errors.append(
                    {
                        "volume": group["volume"],
                        "message": _failure(manga_id, group["volume"], exc),
                    }
                )
        if not books:
            raise AssemblyConflict(
                "No covered books have all their chapter files ready for assembly"
            )
        plan = {"manga_id": manga_id, "books": books, "errors": errors}
        return {**plan, "confirmation_snapshot": self._sign(plan)}

    async def assemble(
        self, manga_id: str, confirmation_snapshot: str | None
    ) -> dict[str, Any]:
        self.service.assert_mutations_allowed()
        plan = await asyncio.to_thread(self.preview, manga_id)
        if confirmation_snapshot is None or not hmac.compare_digest(
            confirmation_snapshot, plan["confirmation_snapshot"]
        ):
            raise AssemblyConflict(
                "Series or files changed. Preview all covered books again"
            )
        assembled, errors = [], list(plan["errors"])
        for book in plan["books"]:
            try:
                assembled.append(
                    await self.assembler.assemble(
                        manga_id, book["volume"], book["confirmation_snapshot"]
                    )
                )
            except Exception as exc:  # noqa: BLE001 - reported for this book only
                errors.append(
                    {
                        "volume": book["volume"],
                        "message": _failure(manga_id, book["volume"], exc),
                    }
                )
        remaining = await asyncio.to_thread(load_series_units, self.database, manga_id)
        return {
            "assembled": assembled,
            "errors": errors,
            "remaining": [
                book["volume"] for book in remaining["books"] if book["can_assemble"]
            ],
        }

    async def run_automatic(self, *, limit: int = 4) -> dict[str, Any]:
        result: dict[str, Any] = {"assembled": 0, "errors": []}
        if (
            not self.service.settings.assemble_books_automatically
            or self._busy()
            or self.service.settings.restored_safe_mode
        ):
            return result
        self.service.assert_mutations_allowed()
        with self.database.connect() as connection:
            series = [
                str(row["id"])
                for row in connection.execute(
                    """SELECT m.id FROM manga m WHERE m.monitored=1
                    AND COALESCE(m.library_status_override, '') != 'up_to_date'
                    AND EXISTS (SELECT 1 FROM chapter_release c
                        WHERE c.manga_id=m.id AND c.downloaded=1
                        AND COALESCE(c.release_unit, 'chapter') = 'chapter')
                    ORDER BY m.id"""
                )
            ]
        retries: list[tuple[str, str]] = []
        for manga_id in series:
            groups = await asyncio.to_thread(load_series_units, self.database, manga_id)
            if groups.get("form") != "volumes":
                continue
            for group in groups["books"]:
                key = (manga_id, group["volume"])
                if not group["can_assemble"]:
                    self._failures.pop(key, None)
                elif key in self._failures:
                    if self._failures[key][1] <= monotonic():
                        retries.append(key)
                elif not await self._attempt(key, result, limit):
                    return result
        # Books that never failed go first, or old failures could take every pass.
        for key in sorted(retries, key=lambda key: self._failures[key][1]):
            if not await self._attempt(key, result, limit):
                break
        return result

    async def _attempt(
        self, key: tuple[str, str], result: dict[str, Any], limit: int
    ) -> bool:
        """Build one book, unless this pass has to end."""

        if (
            result["assembled"] >= limit
            or len(result["errors"]) >= MAX_FAILURES_PER_PASS
            or not self.service.settings.assemble_books_automatically
            or self._busy()
        ):
            return False
        manga_id, volume = key
        try:
            preview = await asyncio.to_thread(self.assembler.preview, manga_id, volume)
            await self.assembler.assemble(
                manga_id, volume, preview["confirmation_snapshot"]
            )
        except Exception as exc:  # noqa: BLE001 - reported for this book only
            result["errors"].append(
                {
                    "manga_id": manga_id,
                    "volume": volume,
                    "message": _failure(manga_id, volume, exc),
                }
            )
            if isinstance(exc, (LibraryUnavailable, RecoveryBlocked)):
                return False  # The library is at fault, not this book.
            count = self._failures.get(key, (0, 0.0))[0] + 1
            delay = min(RETRY_SECONDS * 2 ** min(count - 1, 10), MAX_RETRY_SECONDS)
            self._failures[key] = (count, monotonic() + delay)
        else:
            self._failures.pop(key, None)
            result["assembled"] += 1
        return True


def register_assembly_batch_routes(app: FastAPI, batch: BookAssemblyBatch) -> None:
    @app.post("/api/manga/{manga_id}/assemble")
    async def assemble_books(
        manga_id: str,
        dry_run: bool = False,
        confirmation_snapshot: str | None = Query(
            default=None, min_length=64, max_length=64, pattern="^[0-9a-f]{64}$"
        ),
    ):
        try:
            if dry_run:
                return await asyncio.to_thread(batch.preview, manga_id)
            return await batch.assemble(manga_id, confirmation_snapshot)
        except KeyError as exc:
            raise HTTPException(404, "Series not found") from exc
        except AssemblyConflict as exc:
            raise HTTPException(409, exc.detail) from exc
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(503, str(exc)) from exc
        except UnsafeLibraryPath as exc:
            raise HTTPException(409, str(exc)) from exc
