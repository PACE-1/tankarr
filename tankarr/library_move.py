"""Move a whole series from one library folder to another.

The files are copied, read back and compared before anything else changes; the
originals are deleted last. One row in ``library_move`` is the journal:

``queued``      nothing on disk that matters
``copying``     copies grow in ``.tankarr-move-<id>`` inside the target folder;
                the series still lives in the old folder
``publishing``  the finished copies get their final names; undone after a crash
``cleaning``    the database names the new folder; the originals are deleted,
                and that is finished after a crash
``failed``      stopped with a reason, nothing changed; waits for the operator

Copying runs without the library lock, so imports and other changes go on. The
rest runs under it, after a check that nothing changed since the copy: what did
change is copied again. An original is deleted only while its copy is proven
and the original itself is the file that was copied. In doubt it stays.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tankarr.archive import publish_without_overwrite, sha256
from tankarr.database import ACTIVE_DOWNLOAD_STATUSES, ADOPTED_PROVIDER, utc_now
from tankarr.failures import LibraryUnavailable, UnsafeLibraryPath
from tankarr.library_roots import MAIN, LibraryRootError
from tankarr.service import MANAGED_ARTWORK_SUFFIXES, RecoveryBlocked

logger = logging.getLogger(__name__)

STAGING_PREFIX = ".tankarr-move-"
_STAGING = re.compile(re.escape(STAGING_PREFIX) + r"[0-9a-f]{32}")
_CHUNK = 1024 * 1024
# Copy rounds before a series that keeps changing has to wait.
MAX_ROUNDS = 5
RETRY_SECONDS = 60.0
# How long finished copies wait for a running download of the series.
BUSY_TRIES, BUSY_SECONDS = 60, 10.0


class MoveError(RuntimeError):
    """The move cannot be done; the message says why. Nothing was changed."""


class MoveWaiting(RuntimeError):
    """The move is tried again later, for example when a download is done."""


class MoveCancelled(RuntimeError):
    """The operator or a shutdown stopped the copy."""


@dataclass
class MovedFile:
    source: str
    relative: str
    # size, mtime in ns, device and inode of the original that was copied
    original: list[int]
    # [chapter id, recorded path] of the releases in this file; none for a cover
    chapters: list[list[str]] = field(default_factory=list)
    sha256: str = ""
    copy: list[int] | None = None
    # A cover that the new folder already holds, byte for byte. It is not
    # copied, and it is never taken back.
    present: bool = False


def fingerprint(path: Path) -> list[int]:
    stat = path.lstat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino]


def _read_back(path: Path) -> str:
    """Hash what the disk holds, not what is still in memory."""

    with path.open("rb") as handle:
        if hasattr(os, "posix_fadvise"):
            with suppress(OSError):
                os.posix_fadvise(handle.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


class LibraryMoves:
    def __init__(self, service: Any):
        self.service = service
        self.roots = service.roots
        self.database = service.database
        self.settings = service.settings
        self.wake = asyncio.Event()
        self._stop = threading.Event()
        self._running: str | None = None
        self._cancelled: set[str] = set()
        self._progress: dict[str, tuple[int, int]] = {}
        # Copies without a journal row may lie in a folder; look for them once.
        self._sweep_due = True

    # ------------------------------ journal --------------------------------

    def _rows(self, where: str = "", *parameters: Any) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM library_move {where} ORDER BY created_at, id",
                parameters,
            ).fetchall()
        return [{**dict(row), "files": json.loads(row["files_json"])} for row in rows]

    def _row(self, move_id: str) -> dict[str, Any] | None:
        return next(iter(self._rows("WHERE id=?", move_id)), None)

    def _save(self, move_id: str, **changes: Any) -> None:
        columns = ", ".join(f"{name}=?" for name in changes)
        with self.database.connect() as connection:
            connection.execute(
                f"UPDATE library_move SET {columns} WHERE id=?",
                (*changes.values(), move_id),
            )

    @contextmanager
    def _durable(self) -> Iterator[Any]:
        """A transaction that is on the disk when it returns.

        The database normally may lose its last commits in a power cut. The
        originals must not be deleted on the word of such a commit.
        """

        with self.database.connect() as connection:
            connection.execute("PRAGMA synchronous=FULL")
            try:
                yield connection
                connection.commit()
            finally:
                connection.rollback()
                connection.execute("PRAGMA synchronous=NORMAL")

    def _forget(self, move_id: str) -> None:
        with self.database.connect() as connection:
            connection.execute("DELETE FROM library_move WHERE id=?", (move_id,))
        self._progress.pop(move_id, None)
        self._cancelled.discard(move_id)

    def _view(self, move: dict[str, Any]) -> dict[str, Any]:
        done, total = self._progress.get(move["id"], (0, 0))
        return {
            "id": move["id"],
            "manga_id": move["manga_id"],
            "source": move["source_root"] or MAIN,
            "target": move["target_root"] or MAIN,
            "state": move["state"],
            "message": move["message"],
            "bytes_done": done,
            "bytes_total": total,
        }

    def listing(self) -> list[dict[str, Any]]:
        return [self._view(move) for move in self._rows()]

    # ------------------------------ requests -------------------------------

    def request(self, manga_id: str, choice: str) -> dict[str, Any]:
        """Queue a move. The caller holds the library lock."""

        target = self.roots.requested(choice or MAIN, lambda: "")
        manga = self.database.get_manga(manga_id, include_logical_counts=False)
        source = manga.get("library_root_id")
        if source == target:
            raise LibraryRootError("The series is already in that folder")
        for root_id in (source, target):
            self._folder(root_id)
        current = next(iter(self._rows("WHERE manga_id=?", manga_id)), None)
        if current is not None:
            if current["state"] != "failed":
                raise LibraryRootError("This series is already being moved")
            self._forget(current["id"])
            self._sweep_due = True
        move_id = uuid.uuid4().hex
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO library_move (id, manga_id, source_root, target_root, "
                "state, created_at) VALUES (?,?,?,?,'queued',?)",
                (move_id, manga_id, source, target, utc_now()),
            )
        return self._view(self._row(move_id))

    def cancel(self, move_id: str) -> dict[str, Any]:
        """Stop a move that has not changed the library yet."""

        move = self._row(move_id)
        if move is None:
            raise KeyError(move_id)
        if move["state"] in {"publishing", "cleaning"}:
            raise LibraryRootError("The files are already being put in place")
        if self._running == move_id:
            self._cancelled.add(move_id)
        else:
            self._forget(move_id)
            self._sweep_due = True
        return {"cancelled": move_id}

    # ------------------------------- worker --------------------------------

    async def loop(self) -> None:
        while True:
            try:
                await self.run_pending()
            except Exception:  # noqa: BLE001 - keep the durable worker alive
                logger.exception("Unable to process the queued library moves")
            self.wake.clear()
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), 15)

    async def run_pending(self) -> None:
        for move in await asyncio.to_thread(
            self._rows,
            "WHERE state='failed' AND manga_id NOT IN (SELECT id FROM manga)",
        ):
            # Its series was deleted, and with it the page that shows this move.
            self._forget(move["id"])
            self._sweep_due = True
        if self._sweep_due:
            await asyncio.to_thread(self._sweep)
        now = datetime.now(UTC).timestamp()
        for move in await asyncio.to_thread(self._rows, "WHERE state<>'failed'"):
            if move["retry_after"] <= now:
                await self._run(move)

    def _sweep(self) -> None:
        """Delete copies that no journal row knows. They are never originals."""

        # A move that failed keeps its message, but starts over with new copies.
        known = {
            f"{STAGING_PREFIX}{move['id']}"
            for move in self._rows()
            if move["state"] != "failed"
        }
        folders = [None, *(root.id for root in self.roots.additional())]
        self._sweep_due = False
        for root_id in folders:
            try:
                for path in self._folder(root_id).glob(f"{STAGING_PREFIX}*"):
                    if (
                        path.name not in known
                        and _STAGING.fullmatch(path.name)
                        and not path.is_symlink()
                    ):
                        shutil.rmtree(path)
            except (OSError, LibraryUnavailable):
                self._sweep_due = True

    async def _run(self, move: dict[str, Any]) -> None:
        move_id = move["id"]
        self._running = move_id
        retry_at = datetime.now(UTC).timestamp() + RETRY_SECONDS
        try:
            if move["state"] == "publishing":
                await self._locked(self._undo, move_id)
            if move["state"] == "cleaning":
                await self._locked(self._clean, move_id)
            else:
                await self._copy_and_publish(move_id)
        except asyncio.CancelledError:
            # A shutdown. The journal says how to go on.
            raise
        except MoveCancelled:
            await self._settle(move_id, None)
        except (MoveWaiting, LibraryUnavailable) as exc:
            await self._settle(move_id, "queued", str(exc), retry_at)
        except (MoveError, UnsafeLibraryPath) as exc:
            await self._settle(move_id, "failed", str(exc))
        except RecoveryBlocked as exc:
            # No file may change now, so not even the copies are cleared.
            self._save(move_id, message=str(exc), retry_after=retry_at)
        except Exception as exc:  # noqa: BLE001 - reported on the series page
            if isinstance(exc, OSError) and (
                away := await asyncio.to_thread(self._folder_away, move)
            ):
                # Its disk went away in the middle: wait for it.
                await self._settle(move_id, "queued", away, retry_at)
                return
            logger.exception("Library move %s stopped", move_id)
            message = f"{type(exc).__name__}: {exc}"
            if isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, errno.EDQUOT}:
                message = "The disk of the new folder is full"
            await self._settle(move_id, "failed", message)
        else:
            await self._after_move()
        finally:
            self._running = None
            self._progress.pop(move_id, None)

    async def _locked(self, function: Callable[..., Any], *args: Any) -> Any:
        async with self.service._mutation_lock:
            self.service.assert_mutations_allowed()
            return await self.service._finish_import_thread(function, *args)

    async def _settle(
        self,
        move_id: str,
        state: str | None,
        message: str = "",
        retry_after: float = 0.0,
    ) -> None:
        """Return to a safe state: undo, drop the copies, say what happened."""

        def settle() -> None:
            move = self._row(move_id)
            if move is None:
                return
            if move["state"] == "cleaning":
                # The series has moved. Only the originals remain to be deleted.
                self._save(move_id, message=message, retry_after=retry_after or 1.0)
                return
            try:
                if move["state"] == "publishing":
                    self._undo(move_id)
                self._wipe_staging(move)
            except (OSError, LibraryUnavailable) as exc:
                logger.warning("Copies of library move %s remain: %s", move_id, exc)
                if move["state"] == "publishing":
                    # Undone first when its folder is back.
                    self._save(
                        move_id,
                        message=message,
                        retry_after=datetime.now(UTC).timestamp() + RETRY_SECONDS,
                    )
                    return
                self._sweep_due = True
            if state is None or not self._series_exists(move["manga_id"]):
                self._forget(move_id)
            else:
                self._save(
                    move_id,
                    state=state,
                    message=message[:1000],
                    retry_after=retry_after,
                    files_json="[]",
                )

        async with self.service._mutation_lock:
            await self.service._finish_import_thread(settle)

    def _series_exists(self, manga_id: str) -> bool:
        try:
            self.database.get_manga(manga_id, include_logical_counts=False)
        except KeyError:
            return False
        return True

    async def _after_move(self) -> None:
        """The reader looks for the books where they are now."""

        try:
            await self.service.refresh_komga_library(reason="manual")
        except Exception:  # noqa: BLE001 - the periodic scan follows anyway
            logger.warning("Unable to refresh the reader after a move", exc_info=True)

    # ------------------------------- folders -------------------------------

    def _folder(self, root_id: str | None) -> Path:
        if root_id is None:
            return self.service._library_root()
        try:
            root = self.roots.get(root_id)
        except KeyError as exc:
            raise MoveError("That library folder does not exist") from exc
        return self.service._additional_root(root)

    def _folder_away(self, move: dict[str, Any]) -> str:
        """Why one of the two folders cannot be used now, or nothing."""

        try:
            self._folder(move["source_root"])
            self._folder(move["target_root"])
        except LibraryUnavailable as exc:
            return str(exc)
        return ""

    def _staging(self, move: dict[str, Any]) -> Path:
        return self._folder(move["target_root"]) / f"{STAGING_PREFIX}{move['id']}"

    def _wipe_staging(self, move: dict[str, Any]) -> None:
        """Delete the copies of one move. They are never the only copy."""

        staging = self._staging(move)
        if _STAGING.fullmatch(staging.name) and staging.is_dir():
            if staging.is_symlink():
                raise UnsafeLibraryPath(f"Unsafe move folder: {staging}")
            shutil.rmtree(staging)

    # -------------------------------- plan ---------------------------------

    def _plan(self, move: dict[str, Any]) -> tuple[list[MovedFile], Path, Path]:
        """Every file of the series and where it goes. Needs the library lock."""

        service, manga_id = self.service, move["manga_id"]
        try:
            manga = self.database.get_manga(manga_id, include_logical_counts=False)
        except KeyError as exc:
            raise MoveCancelled from exc
        if manga.get("library_root_id") != move["source_root"]:
            raise MoveError("The series is no longer in the folder it was in")
        source_root = self._folder(move["source_root"])
        target_root = self._folder(move["target_root"])
        self._refuse_unfinished_work(manga_id, source_root)
        chapter_ids: set[str] = set()
        owners: dict[Path, MovedFile] = {}
        for chapter in self.database.list_all_chapters(manga_id):
            chapter_ids.add(str(chapter["id"]))
            if (
                not chapter.get("downloaded")
                or not chapter.get("library_path")
                or chapter.get("provider") == ADOPTED_PROVIDER
            ):
                continue
            path = service._recorded_library_path(
                str(chapter["library_path"]), source_root
            )
            if path not in owners:
                if not path.is_file():
                    raise MoveError(f"A file of the series is missing: {path}")
                owners[path] = self._entry(path, source_root)
            owners[path].chapters.append(
                [str(chapter["id"]), str(chapter["library_path"])]
            )
        covers = {
            cover
            for path in owners
            for suffix in MANAGED_ARTWORK_SUFFIXES
            for cover in (path.with_suffix(suffix), path.parent / f"cover{suffix}")
            if os.path.lexists(cover)
        }
        files = [
            *owners.values(),
            *(
                self._entry(
                    service._confined_artwork_sidecar(cover, source_root), source_root
                )
                for cover in sorted(covers)
            ),
        ]
        service._assert_library_paths_not_shared(manga_id, chapter_ids, list(owners))
        protection = service.readonly_guard.protection()
        for item in files:
            destination = service._confined_regular_file(
                target_root / item.relative, target_root
            )
            if not os.path.lexists(destination):
                continue
            if not item.chapters and self._adopt_present(item, destination):
                continue
            if protection.owned(destination) or not self._is_leftover(destination):
                raise MoveError(f"A file is already there: {destination}")
        return files, source_root, target_root

    @staticmethod
    def _adopt_present(item: MovedFile, destination: Path) -> bool:
        """Accept a cover that is in the new folder already."""

        source = Path(item.source)
        if destination.stat().st_size != item.original[0]:
            return False
        digest = sha256(source)
        if sha256(destination) != digest or fingerprint(source) != item.original:
            return False
        item.sha256, item.copy, item.present = digest, fingerprint(destination), True
        return True

    @staticmethod
    def _is_leftover(path: Path) -> bool:
        """A poster whose book is gone, left behind in the new folder."""

        if path.suffix.lower() not in MANAGED_ARTWORK_SUFFIXES or not path.is_file():
            return False
        return not any(
            path.stem in {"cover", other.stem}
            for other in path.parent.iterdir()
            if other.suffix.lower() not in MANAGED_ARTWORK_SUFFIXES
            and not other.name.startswith(".")
        )

    @staticmethod
    def _entry(path: Path, source_root: Path) -> MovedFile:
        return MovedFile(
            source=str(path),
            relative=path.relative_to(source_root).as_posix(),
            original=fingerprint(path),
        )

    def _refuse_unfinished_work(self, manga_id: str, source_root: Path) -> None:
        with self.database.connect() as connection:
            self._refuse_running_jobs(connection, manga_id)
            unfinished = connection.execute(
                "SELECT job.planned_path FROM download_job AS job "
                "JOIN chapter_release AS chapter ON chapter.id=job.chapter_id "
                "WHERE job.manga_id=? AND job.planned_path IS NOT NULL "
                "AND job.status<>'completed' AND chapter.downloaded=0",
                (manga_id,),
            ).fetchall()
        for row in unfinished:
            with suppress(UnsafeLibraryPath):
                path = self.service._recorded_library_path(str(row[0]), source_root)
                if path.exists():
                    raise MoveWaiting("Waiting for an unfinished import of this series")

    @staticmethod
    def _refuse_running_jobs(connection: Any, manga_id: str) -> None:
        marks = ",".join("?" for _ in ACTIVE_DOWNLOAD_STATUSES)
        running = connection.execute(
            f"SELECT 1 FROM download_job WHERE manga_id=? AND status IN ({marks}) "
            "UNION ALL SELECT 1 FROM torrent_download "
            "WHERE manga_id=? AND status='importing' LIMIT 1",
            (manga_id, *ACTIVE_DOWNLOAD_STATUSES, manga_id),
        ).fetchone()
        if running is not None:
            raise MoveWaiting("Waiting for a running download of this series")

    # -------------------------------- copy ---------------------------------

    async def _copy_and_publish(self, move_id: str) -> None:
        """Copy, then publish what is proven; copy again what changed."""

        copied: dict[str, MovedFile] = {}
        await self._locked(self._start, move_id)
        rounds, waits = MAX_ROUNDS, BUSY_TRIES
        while rounds:
            try:
                files, target_root = await self._locked(
                    self._next_round, move_id, copied
                )
            except MoveWaiting:
                if not copied or not waits:
                    raise
                waits -= 1
                await asyncio.sleep(BUSY_SECONDS)
                continue
            if files is None:
                return
            rounds -= 1
            await self._copy_thread(move_id, files, target_root, copied)
        raise MoveWaiting("Waiting: the series keeps changing while it is copied")

    def _start(self, move_id: str) -> None:
        move = self._row(move_id)
        if move is None:
            raise MoveCancelled
        self._wipe_staging(move)
        self._save(move_id, state="copying", message="")

    def _next_round(
        self, move_id: str, copied: dict[str, MovedFile]
    ) -> tuple[list[MovedFile] | None, Path]:
        """What still has to be copied, or publish when nothing is left."""

        if move_id in self._cancelled:
            raise MoveCancelled
        move = self._row(move_id)
        if move is None:
            raise MoveCancelled
        files, source_root, target_root = self._plan(move)
        pending = []
        for item in files:
            if item.present:
                continue
            done = copied.get(item.source)
            if (
                done is None
                or done.original != item.original
                or done.relative != item.relative
            ):
                pending.append(item)
            else:
                item.sha256, item.copy = done.sha256, done.copy
        total = sum(item.original[0] for item in files)
        missing = sum(item.original[0] for item in pending)
        self._progress[move_id] = (total - missing, total)
        if not pending:
            leftovers = [
                path
                for path in (
                    target_root / item.relative for item in files if not item.present
                )
                if self._is_leftover(path)
            ]
            if leftovers:
                self.service.recycle_leftover_artwork(leftovers)
            try:
                self._publish(move, files, source_root, target_root)
            except (MoveWaiting, MoveError):
                # Undone before the lock is free: an import that waits for it
                # may replace an original, and the copy would then stay behind
                # and stop the next try.
                with suppress(OSError, LibraryUnavailable, MoveError):
                    self._undo(move_id)
                copied.clear()  # the undo deleted them
                raise
            self._clean(move_id, fresh=True)
            return None, target_root
        free = shutil.disk_usage(target_root).free
        reserve = int(self.settings.import_disk_reserve_bytes)
        if missing + reserve > free:
            raise MoveError(
                f"Not enough space in the new folder: {missing // 1024**2:,} MiB to "
                f"copy and {reserve // 1024**2:,} MiB in reserve, "
                f"{free // 1024**2:,} MiB free"
            )
        return pending, target_root

    async def _copy_thread(
        self,
        move_id: str,
        files: list[MovedFile],
        target_root: Path,
        copied: dict[str, MovedFile],
    ) -> None:
        self._stop.clear()
        task = asyncio.create_task(
            asyncio.to_thread(self._copy_files, move_id, files, target_root, copied)
        )
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            self._stop.set()
            await asyncio.gather(task, return_exceptions=True)
            raise

    def _copy_files(
        self,
        move_id: str,
        files: list[MovedFile],
        target_root: Path,
        copied: dict[str, MovedFile],
    ) -> None:
        staging = target_root / f"{STAGING_PREFIX}{move_id}"
        self._folder((self._row(move_id) or {}).get("target_root"))
        staging.mkdir(exist_ok=True)
        for item in files:
            source = Path(item.source)
            stage = self._stage(staging, item)
            stage.unlink(missing_ok=True)
            try:
                digest = self._copy(move_id, source, stage)
                unchanged = fingerprint(source) == item.original
            except FileNotFoundError:
                # Gone or renamed meanwhile; the next plan knows. But a folder
                # that went away must stop the move here.
                if not source.exists():
                    stage.unlink(missing_ok=True)
                    self._folder((self._row(move_id) or {}).get("source_root"))
                    continue
                raise
            if not unchanged:
                continue
            if stage.stat().st_size != item.original[0] or _read_back(stage) != digest:
                raise MoveError(f"The copy differs from the original: {source}")
            item.sha256, item.copy = digest, fingerprint(stage)
            copied[item.source] = item
        self.service._fsync_directories({staging, target_root})

    @staticmethod
    def _stage(staging: Path, item: MovedFile) -> Path:
        name = hashlib.sha256(item.relative.encode("utf-8", "surrogateescape"))
        return staging / f"{name.hexdigest()}.part"

    def _copy(self, move_id: str, source: Path, stage: Path) -> str:
        digest = hashlib.sha256()
        with source.open("rb") as reader, stage.open("xb") as writer:
            for chunk in iter(lambda: reader.read(_CHUNK), b""):
                if self._stop.is_set() or move_id in self._cancelled:
                    raise MoveCancelled
                digest.update(chunk)
                writer.write(chunk)
                done, total = self._progress.get(move_id, (0, 0))
                self._progress[move_id] = (done + len(chunk), total)
            writer.flush()
            stat = os.fstat(reader.fileno())
            with suppress(OSError):
                os.utime(stage, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            os.fsync(writer.fileno())
        return digest.hexdigest()

    # ------------------------------- publish -------------------------------

    def _publish(
        self,
        move: dict[str, Any],
        files: list[MovedFile],
        source_root: Path,
        target_root: Path,
    ) -> None:
        """Final names, then one transaction. Runs under the library lock."""

        staging = target_root / f"{STAGING_PREFIX}{move['id']}"
        for item in files:
            stage = (
                target_root / item.relative
                if item.present
                else self._stage(staging, item)
            )
            if not item.sha256 or fingerprint(stage) != item.copy:
                raise MoveError(f"The copy of {item.source} changed")
        with self._durable() as connection:
            connection.execute(
                "UPDATE library_move SET state='publishing', files_json=? WHERE id=?",
                (json.dumps([asdict(item) for item in files]), move["id"]),
            )
        parents = set()
        published = []
        for item in files:
            if item.present:
                continue
            destination = self.service._confined_regular_file(
                target_root / item.relative, target_root
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                publish_without_overwrite(self._stage(staging, item), destination)
            except FileExistsError as exc:
                raise MoveError(f"A file is already there: {destination}") from exc
            published.append(destination)
            parents.update((destination.parent, *destination.parent.parents))
        self.service._fsync_directories(
            {path for path in parents if path.is_relative_to(target_root)}
        )
        self.service.readonly_guard.record(published)
        self._commit(move, files, source_root, target_root)

    def _commit(
        self,
        move: dict[str, Any],
        files: list[MovedFile],
        source_root: Path,
        target_root: Path,
    ) -> None:
        """The series, its files and its jobs change folder together."""

        manga_id, now = move["manga_id"], utc_now()

        def moved(raw: str) -> str | None:
            try:
                path = self.service._recorded_library_path(raw, source_root)
            except UnsafeLibraryPath:
                return None
            return str(target_root / path.relative_to(source_root))

        with self._durable() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._refuse_running_jobs(connection, manga_id)
            changed = connection.execute(
                "UPDATE manga SET library_root_id=?, updated_at=? "
                "WHERE id=? AND library_root_id IS ?",
                (move["target_root"], now, manga_id, move["source_root"]),
            )
            if changed.rowcount != 1:
                raise MoveError("The series changed while it was moved")
            for item in files:
                for chapter_id, recorded in item.chapters:
                    changed = connection.execute(
                        "UPDATE chapter_release SET library_path=?, updated_at=? "
                        "WHERE id=? AND manga_id=? AND downloaded=1 "
                        "AND library_path=?",
                        (
                            str(target_root / item.relative),
                            now,
                            chapter_id,
                            manga_id,
                            recorded,
                        ),
                    )
                    if changed.rowcount != 1:
                        raise MoveError("A chapter changed while it was moved")
            for row in connection.execute(
                "SELECT id, planned_path, result_path FROM download_job "
                "WHERE manga_id=? AND (planned_path IS NOT NULL "
                "OR result_path IS NOT NULL)",
                (manga_id,),
            ).fetchall():
                for column in ("planned_path", "result_path"):
                    path = moved(str(row[column])) if row[column] else None
                    if path is not None:
                        connection.execute(
                            f"UPDATE download_job SET {column}=? WHERE id=?",
                            (path, row["id"]),
                        )
            connection.execute(
                "UPDATE library_move SET state='cleaning' WHERE id=?", (move["id"],)
            )

    # ---------------------------- undo and clean ---------------------------

    def _undo(self, move_id: str) -> None:
        """Take back final names that the database never learned about."""

        move = self._row(move_id)
        if move is None or move["state"] != "publishing":
            return
        self._folder(move["source_root"])
        target_root = self._folder(move["target_root"])
        staging = target_root / f"{STAGING_PREFIX}{move_id}"
        parents = set()
        protection = self.service.readonly_guard.protection()
        for item in self._files(move):
            if item.present:
                continue
            destination = target_root / item.relative
            parents.add(destination.parent)
            stage = self._stage(staging, item)
            if not os.path.lexists(destination):
                continue
            if stage.exists():
                # Never got its final name, or got it as a second name first.
                if stage.samefile(destination):
                    destination.unlink()
                continue
            if (
                protection.adopted(destination)
                or not self._same(destination, item)
                or not self._same(Path(item.source), item)
            ):
                logger.warning("Library move %s leaves %s", move_id, destination)
                continue
            destination.unlink()
        self.service._fsync_directories(parents)
        self.service._remove_empty_directories(parents, target_root)
        self._wipe_staging(move)
        self._save(move_id, state="queued", files_json="[]")

    @staticmethod
    def _files(move: dict[str, Any]) -> list[MovedFile]:
        return [MovedFile(**item) for item in move["files"]]

    @staticmethod
    def _same(path: Path, item: MovedFile) -> bool:
        """Whether a regular file holds exactly the bytes that were copied."""

        try:
            return (
                not path.is_symlink()
                and path.is_file()
                and path.stat().st_size == item.original[0]
                and sha256(path) == item.sha256
            )
        except OSError:
            return False

    def _clean(self, move_id: str, fresh: bool = False) -> None:
        """Delete the originals. ``fresh``: in the pass that published them."""

        move = self._row(move_id)
        if move is None or move["state"] != "cleaning":
            return
        source_root = self._folder(move["source_root"])
        target_root = self._folder(move["target_root"])
        files = self._files(move)
        claimed = self.database.owned_library_paths(item.source for item in files)
        parents, kept = set(), 0
        protection = self.service.readonly_guard.protection()
        # Covers last: a folder that keeps other books keeps its cover too.
        for item in sorted(files, key=lambda entry: not entry.chapters):
            source, copy = Path(item.source), target_root / item.relative
            if not os.path.lexists(source):
                continue
            if (
                item.source in claimed
                or (
                    protection.adopted(source)
                    if item.chapters
                    else protection.owned(source)
                )
                or not self._proven(source, item.original, item, fresh)
                or not self._proven(copy, item.copy, item, fresh)
                or (not item.chapters and self._has_books(source))
            ):
                kept += 1
                logger.warning("Library move %s leaves %s", move_id, source)
                continue
            source.unlink()
            parents.add(source.parent)
        self.service._fsync_directories(parents)
        self.service._remove_empty_directories(parents, source_root)
        self._wipe_staging(move)
        self._forget(move_id)
        logger.info(
            "Series %s moved to %s (%d files, %d originals kept)",
            move["manga_id"],
            target_root,
            len(files),
            kept,
        )

    def _proven(
        self, path: Path, known: Iterable[int] | None, item: MovedFile, fresh: bool
    ) -> bool:
        try:
            if fresh and known is not None and fingerprint(path) == list(known):
                return True  # the very file that was hashed moments ago
        except OSError:
            return False
        return self._same(path, item)

    @staticmethod
    def _has_books(cover: Path) -> bool:
        return cover.stem == "cover" and any(cover.parent.glob("*.cbz"))
