"""One download job from its claim to the published file.

Also what happens when it does not work: retries of a source that is briefly
away, the pause for a local fault such as a full disk, and the recovery of an
import that a restart cut off.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

import httpx

from tankarr import page_quality
from tankarr.archive import (
    ImportDurabilityError,
    fsync_directory,
    install_atomically,
    package_cbz_validated,
    sha256,
    validate_cbz,
)
from tankarr.chapter_mapping import canonical_number
from tankarr.error_text import failure_text
from tankarr.failures import (
    LOCAL,
    RELEASE,
    REVIEW,
    SERVICE,
    LibraryRootUnavailable,
    LibraryUnavailable,
    UnsafeLibraryPath,
    disk_full,
    failure_scope,
    needs_person,
    pauses_downloads,
)
from tankarr.library_roots import LibraryRoot
from tankarr.metadata.publications import publication_metadata_key
from tankarr.naming import chapter_filename, final_library_path
from tankarr.providers.base import ProviderRequestError, ProviderUnavailableError
from tankarr.redaction import redact_secrets
from tankarr.service_common import (
    SUPERSEDED_FILE_CHANGED,
    DegradedPagesError,
    RecoveryBlocked,
    _release_source_key,
)
from tankarr.source_circuit import source_gate_key

# One log name for the whole class, wherever a method lives.
logger = logging.getLogger("tankarr.service")


class DownloadJobs:
    """The download job methods of ``TankarrService``."""

    # Exception names that indicate the source infrastructure failed, not the
    # release itself: retries were already exhausted at the HTTP layer, and a
    # rebooted or briefly unreachable engine must not condemn a good release.
    TRANSIENT_RETRIES = 3
    TRANSIENT_PAUSE_SECONDS = 30.0

    # A job that a local fault stops: first pause, longest pause, and how many
    # attempts before a person is asked to look.
    LOCAL_ATTEMPTS = 5
    LOCAL_PAUSE_SECONDS = 60.0
    LOCAL_PAUSE_LIMIT = 900.0

    def _transient_attempt(self, job_id: int, *, local: bool = False) -> int:
        """Read the durable retry ledger, independent of display messages.

        The count belongs to one kind of failure: source outages before an
        import must not use up the attempts to finish it.
        """
        try:
            job = self.database.get_job(job_id)
        except KeyError:
            return 1
        if (job.get("failure_scope") == LOCAL) is not local:
            return 1
        return int(job.get("retry_count") or 0) + 1

    # How long a download waits for a library folder that is not mounted.
    FOLDER_RETRY_SECONDS = 300.0

    def _wait_for_folder(self, job_id: int, exc: LibraryRootUnavailable) -> None:
        """Keep one job queued; downloads into the other folders go on."""

        self.database.update_job(
            job_id,
            status="queued",
            progress=0.0,
            next_retry_at=datetime.now(UTC).timestamp() + self.FOLDER_RETRY_SECONDS,
            message=f"Waiting for the library folder: {exc}"[:300],
        )

    def blame_full_folder(self, exc: Exception, manga_id: str) -> Exception:
        """A full disk of an additional folder stops only the series in it.

        The error does not say which disk was full: it is the folder's when
        that has less room left than the disks every download needs.
        """

        folder = self.roots.of_series(manga_id)
        if folder is None or not disk_full(exc):
            return exc
        try:
            free = shutil.disk_usage(folder.path).free
            if any(
                shutil.disk_usage(path).free <= free
                for path in (self.settings.library_dir, self.settings.data_dir)
            ):
                return exc
        except OSError:
            return exc
        self._full_folders[folder.id] = (monotonic(), free)
        return self._folder_full(folder)

    @staticmethod
    def _folder_full(folder: LibraryRoot) -> LibraryRootUnavailable:
        return LibraryRootUnavailable(
            f"Library folder {folder.label} is full: {folder.path}"
        )

    def assert_folder_not_full(self, folder: LibraryRoot) -> None:
        """Do not try again at once, unless room was made meanwhile."""

        since, free = self._full_folders.get(folder.id, (None, 0))
        if since is None or monotonic() - since > self.FOLDER_RETRY_SECONDS:
            return
        if shutil.disk_usage(folder.path).free <= free:
            raise self._folder_full(folder)

    def note_local_fault(self, exc: BaseException) -> None:
        """Pause downloads for a fault of this host and report it in System."""

        now = datetime.now(UTC).timestamp()
        fault = self._local_fault or {"failures": 0, "since": now, "retry_at": 0.0}
        if fault["retry_at"] <= now:
            # Jobs that ran side by side and hit the same fault count once.
            fault["failures"] += 1
            fault["retry_at"] = now + min(
                self.LOCAL_PAUSE_LIMIT,
                self.LOCAL_PAUSE_SECONDS * 2 ** min(fault["failures"] - 1, 10),
            )
        fault["detail"] = redact_secrets(failure_text(exc))[:300]
        if disk_full(exc):
            with suppress(OSError):
                fullest = min(
                    (self.settings.library_dir, self.settings.data_dir),
                    key=lambda path: shutil.disk_usage(path).free,
                )
                fault["detail"] += f" ({fullest})"
        self._local_fault = fault
        logger.warning("Downloads paused by a local fault: %s", fault["detail"])

    def clear_local_fault(self) -> None:
        self._local_fault = None

    def local_fault(self) -> dict[str, Any] | None:
        """The fault that pauses downloads, until an import succeeds again."""

        fault = self._local_fault
        if fault is None:
            return None
        now = datetime.now(UTC).timestamp()
        if now > fault["retry_at"] + self.LOCAL_PAUSE_LIMIT:
            # Nothing met it again: the job that did was removed or finished.
            return None
        return {**fault, "paused": fault["retry_at"] > now}

    TRANSIENT_FAILURE_NAMES = frozenset(
        {
            "ProviderUnavailableError",
            "ConnectError",
            "ConnectTimeout",
            "ReadTimeout",
            "ReadError",
            "WriteError",
            "RemoteProtocolError",
            "PoolTimeout",
            "TimeoutException",
            "ProxyError",
        }
    )

    def _publish_download_import_locked(
        self,
        chapter_id: str,
        staged: Path,
        destination: Path,
        archive_sha256: str,
        supersedes_chapter_id: str | None = None,
    ) -> Path:
        """Publish one prepared archive while the async mutation lock is held.

        Copying, hashing, fsync and post-import organization are intentionally
        synchronous here so the caller can run the complete consistency unit
        in the bounded blocking pool without yielding halfway through it.
        """

        if supersedes_chapter_id:
            self._assert_superseded_file_unchanged(supersedes_chapter_id)
        self.readonly_guard.protection().refuse_owned(destination)
        install_atomically(staged, destination, expected_sha256=archive_sha256)
        self.readonly_guard.record([destination])
        self._record_download(chapter_id, destination, archive_sha256)
        if supersedes_chapter_id:
            self._retire_superseded_download_locked(chapter_id, supersedes_chapter_id)
        return self._organize_imported_chapter_locked(chapter_id, archive_sha256)

    def _assert_superseded_file_unchanged(self, supersedes_chapter_id: str) -> None:
        """Refuse a replacement early when the old file is not the recorded one."""

        try:
            old = self.database.get_chapter(supersedes_chapter_id)
        except KeyError:
            return
        if not old.get("downloaded") or not old.get("library_path"):
            return
        path = self._recorded_library_path(
            str(old["library_path"]), self._series_root(str(old["manga_id"]))
        )
        self.readonly_guard.protection().refuse_adopted([path])
        expected = self._expected_library_digest(old)
        if expected and path.is_file() and sha256(path) != expected:
            raise UnsafeLibraryPath(SUPERSEDED_FILE_CHANGED)

    def _retire_superseded_download_locked(
        self, chapter_id: str, supersedes_chapter_id: str
    ) -> None:
        """Retire the old release only after its replacement is durably published.

        The caller holds the mutation lock and has installed/hash-verified and
        recorded the replacement at its own journalled path. Use the existing
        deletion journal for retirement, then the relocation journal to give
        the new file its canonical name. A failure at either boundary leaves
        at least the new, independently addressable archive recoverable.
        """

        if chapter_id == supersedes_chapter_id:
            return
        replacement = self.database.get_chapter(chapter_id)
        try:
            old = self.database.get_chapter(supersedes_chapter_id)
        except KeyError:
            return
        if (
            old["manga_id"] != replacement["manga_id"]
            or old["language"] != replacement["language"]
        ):
            raise UnsafeLibraryPath(
                "Replacement refers to a different series or language"
            )
        if not old.get("downloaded"):
            return
        if not replacement.get("downloaded") or not replacement.get("library_path"):
            raise RuntimeError(
                "Replacement must be published before retiring the old file"
            )
        from tankarr.assembly_provenance import proven_assembly
        from tankarr.series_unit import is_volume_release

        retiring_assembly = bool(proven_assembly(old))
        if retiring_assembly:
            if (
                not is_volume_release(replacement)
                or canonical_number(old.get("volume"))
                != canonical_number(replacement.get("volume"))
                or replacement.get("provider") == "assembled"
            ):
                raise UnsafeLibraryPath(
                    "Assembly replacement must be an external release of the same book"
                )
            self._replacement_receipt_path(
                {
                    "replacement_chapter_id": chapter_id,
                    "replacement_sha256": replacement.get("library_sha256"),
                    "disposition": "retain",
                },
                organize=False,
            )
        manga_id = str(replacement["manga_id"])
        manga = self.database.get_manga(manga_id)
        paths = self._library_paths_for_chapters(manga, [old])
        self._assert_library_paths_not_shared(manga_id, {supersedes_chapter_id}, paths)
        self.database.assert_chapter_file_deletion_ready(
            manga_id, supersedes_chapter_id
        )
        expected = self._expected_library_digest(old)
        # The old file waits in the recycle bin: a replacement that turns out
        # worse can be undone until the retention period ends.
        quarantine = self._stage_library_files(paths, disposition="retain")
        try:
            if (expected or retiring_assembly) and any(
                original.suffix.casefold() == ".cbz" and sha256(staged) != expected
                for original, staged in quarantine.moved
            ):
                raise UnsafeLibraryPath(SUPERSEDED_FILE_CHANGED)
            if retiring_assembly:
                with self.database.write_snapshot():
                    current = self.database.get_chapter(supersedes_chapter_id)
                    if any(
                        current.get(key) != old.get(key)
                        for key in (
                            "provider",
                            "volume",
                            "language",
                            "release_unit",
                            "downloaded",
                            "library_path",
                            "library_sha256",
                            "assembled_from",
                        )
                    ):
                        raise UnsafeLibraryPath(
                            "Assembled book changed before retirement commit"
                        )
                    self.database.mark_deletion_replacement(
                        quarantine.operation_id,
                        chapter_id,
                        replacement["library_sha256"],
                    )
                    self.database.reset_chapter_file(
                        manga_id, supersedes_chapter_id, quarantine.operation_id
                    )
            else:
                self.database.reset_chapter_file(
                    manga_id, supersedes_chapter_id, quarantine.operation_id
                )
        except Exception as exc:
            self._handle_deletion_database_exception(quarantine, exc)
            raise
        self._commit_file_quarantine(quarantine)
        self.assert_mutations_allowed()

    def _recover_download_import_locked(
        self,
        job_id: int,
        chapter_id: str,
        destination: Path,
        archive_sha256: str,
        evidence: dict[str, Any],
        supersedes_chapter_id: str | None = None,
    ) -> Path:
        self.readonly_guard.protection().refuse_owned(destination)
        self._record_download(chapter_id, destination, archive_sha256)
        self.database.update_job(
            job_id,
            status="importing",
            progress=0.92,
            message="Recovering previously imported library file",
            language_evidence=evidence,
        )
        if supersedes_chapter_id:
            self._retire_superseded_download_locked(chapter_id, supersedes_chapter_id)
        return self._organize_imported_chapter_locked(chapter_id, archive_sha256)

    def _replan_legacy_replacement_locked(
        self, queued: dict[str, Any], chapter: dict[str, Any], planned_path: Path
    ) -> Path | None:
        """Migrate only a queued plan proven to still point at its old archive."""

        superseded = str(queued.get("supersedes_chapter_id") or "")
        if not superseded or chapter.get("downloaded"):
            return planned_path
        try:
            old = self.database.get_chapter(superseded)
        except KeyError:
            return planned_path
        if (
            not old.get("downloaded")
            or old["manga_id"] != chapter["manga_id"]
            or old["language"] != chapter["language"]
            or not old.get("library_path")
            or self._recorded_library_path(
                str(old["library_path"]), self._series_root(str(old["manga_id"]))
            )
            != planned_path
            or not planned_path.is_file()
            or planned_path.is_symlink()
        ):
            return planned_path
        digest = sha256(planned_path)
        archive = (queued.get("language_evidence") or {}).get("archive")
        if isinstance(archive, dict) and archive.get("sha256") == digest:
            # The new file is already present: preserve its persisted recovery
            # ledger, including jobs interrupted between installation and mark.
            return planned_path
        if digest != self._expected_library_digest(old):
            return planned_path
        replacement_path = planned_path.with_name(
            f"tankarr-replacement-{int(queued['id'])}.cbz"
        )
        if not self.database.replan_queued_replacement(
            int(queued["id"]),
            supersedes_chapter_id=superseded,
            expected_path=str(queued["planned_path"]),
            planned_path=replacement_path,
        ):
            return None
        return replacement_path

    async def discard_download_staging(self, job_id: int) -> None:
        """Discard private partial pages after a job has stopped or been removed."""
        work_dir = self.settings.staging_dir / f"job-{job_id}"
        await asyncio.to_thread(shutil.rmtree, work_dir, ignore_errors=True)

    async def process_download_job(self, job_id: int) -> None:
        work_dir: Path | None = None
        retain_download_pages = False
        destination: Path | None = None
        # Read the retry ledger while the job is still queued. Claiming the job
        # replaces its operator-facing message with "Preparing download".
        transient_attempt = self._transient_attempt(job_id)
        local_attempt = self._transient_attempt(job_id, local=True)
        async with self._mutation_lock:
            self.assert_mutations_allowed()
            try:
                queued = self.database.get_job(job_id)
                if queued["status"] != "queued":
                    return
                chapter = self.database.get_chapter(queued["chapter_id"])
                manga = self.database.get_manga(queued["manga_id"])
                acquisition_allowed = self._queued_job_is_acquisition_allowed(
                    str(manga["id"]),
                    str(chapter["id"]),
                    job_id,
                    origin=queued.get("origin"),
                )
                canonical_record = self.database.get_series_metadata(manga["id"])
                canonical = (canonical_record or {}).get("data") or {}
                chapter["metadata"] = next(
                    (
                        item["data"]
                        for item in self.database.list_volume_metadata(manga["id"])
                        if item["volume_key"]
                        == publication_metadata_key(chapter, canonical)
                    ),
                    {},
                )
            except KeyError:
                return
            if chapter["manga_id"] != manga["id"]:
                return
            try:
                library_root = self._series_root(manga)
                if (folder := self.roots.of_series(manga)) is not None:
                    self.assert_folder_not_full(folder)
            except LibraryRootUnavailable as exc:
                self._wait_for_folder(job_id, exc)
                return
            except LibraryUnavailable as exc:
                # The volume is gone for the moment: the job stays queued and
                # the worker backs off; it is downloaded when the library is
                # back, instead of the worker dying with it.
                self.note_local_fault(exc)
                self.database.update_job(
                    job_id, message=f"Waiting for the library: {exc}"[:300]
                )
                return
            recorded_plan: Path | None = None
            if queued.get("planned_path"):
                try:
                    recorded_plan = self._recorded_library_path(
                        str(queued["planned_path"]), library_root
                    )
                except UnsafeLibraryPath:
                    # The library folder changed since the job was queued: the
                    # recorded path is outside it now. Nothing was written there
                    # by this job's plan that can be recovered, so plan again
                    # instead of raising on every pick and blocking the queue.
                    logger.info(
                        "Download job %s: planned path is outside the library; planning again",
                        job_id,
                    )
                    if not self.database.forget_queued_plan(
                        job_id, str(queued["planned_path"])
                    ):
                        return
                    queued = {**queued, "planned_path": None}
            if recorded_plan is not None:
                planned_path = recorded_plan
                try:
                    planned_path = await self._finish_import_thread(
                        self._replan_legacy_replacement_locked,
                        queued,
                        chapter,
                        planned_path,
                    )
                except (OSError, UnsafeLibraryPath, ValueError) as exc:
                    if pauses_downloads(exc):
                        self.note_local_fault(exc)
                        return
                    self.database.update_job(
                        job_id,
                        status="failed",
                        failure_scope=REVIEW,
                        message=f"Unable to verify replacement path: {failure_text(exc)}",
                    )
                    return
                if planned_path is None:
                    # A concurrent claim/cancellation changed the durable plan;
                    # leave the job to its current owner without any file I/O.
                    return
            else:
                try:
                    planned_path = self._confined_library_path(
                        final_library_path(
                            library_root, manga, chapter, self._naming()
                        ),
                        library_root,
                    )
                except (UnsafeLibraryPath, ValueError) as exc:
                    self.database.update_job(
                        job_id,
                        status="failed",
                        failure_scope=REVIEW,
                        message=f"Unable to plan the library path: {failure_text(exc)}"[
                            :300
                        ],
                    )
                    return
                if queued.get("supersedes_chapter_id"):
                    # Both releases normally share a canonical filename. Keep
                    # the current book available while copying/fsyncing the new
                    # one, and persist this distinct path for crash recovery.
                    planned_path = planned_path.with_name(
                        f"tankarr-replacement-{job_id}.cbz"
                    )
            recovering_published_file = bool(
                chapter.get("downloaded")
                and queued.get("planned_path")
                and planned_path.exists()
            )
            job = self.database.claim_queued_job(
                job_id,
                planned_path
                if acquisition_allowed or recovering_published_file
                else None,
                acquisition_allowed=acquisition_allowed or recovering_published_file,
            )
        if job is None:
            # A queued job can be deliberately removed by a delete operation
            # while its stale ID is still waiting in DownloadWorker's queue.
            return
        try:
            if chapter["language"] != job["requested_language"]:
                raise ValueError(
                    f"Chapter language {chapter['language']} does not match requested "
                    f"language {job['requested_language']}"
                )
            destination = self._confined_library_path(
                Path(job["planned_path"]), self._series_root(manga)
            )
            if destination.exists():
                await self._complete_recovered_import(job_id, job, chapter, destination)
                return
            work_dir = self.settings.staging_dir / f"job-{job_id}"
            pages_dir = work_dir / "pages"
            work_dir.mkdir(parents=True, exist_ok=True)

            last_progress_update: float | None = None

            async def progress(completed: int, total: int) -> None:
                nonlocal last_progress_update
                now = monotonic()
                if (
                    completed < total
                    and last_progress_update is not None
                    and now - last_progress_update < 0.5
                ):
                    return
                last_progress_update = now
                value = 0.05 + (completed / max(total, 1)) * 0.58
                await asyncio.to_thread(
                    self.database.update_job,
                    job_id,
                    status="downloading",
                    progress=value,
                    message=f"Downloaded {completed}/{total} pages",
                )

            download_started = monotonic()
            pages = await self.provider_for(chapter.get("provider")).download_pages(
                chapter["id"],
                pages_dir,
                progress,
                concurrency=self.settings.download_concurrency,
            )
            download_seconds = monotonic() - download_started
            self.database.record_source_circuit(
                source_gate_key(
                    chapter.get("provider"),
                    chapter.get("source_url"),
                    chapter.get("source_name"),
                )
            )

            # A source can serve a well-formed archive of thumbnails, or one
            # episode chopped into fragments. The pages are the only evidence
            # of that, and this is the last moment they exist as pages, so the
            # judgement happens here rather than after a bad file is published.
            quality = await asyncio.to_thread(
                self._assess_downloaded_pages,
                str(manga["id"]),
                pages,
                chapter.get("chapter"),
            )

            evidence = {
                "provider": {
                    "name": chapter.get("provider"),
                    "declared_language": chapter["language"],
                    "requested_language": job["requested_language"],
                    "verdict": "confirmed",
                },
                "pages": quality,
            }
            if quality["verdict"] == page_quality.DEGRADED and (
                "taller than they are wide" in str(quality.get("reason") or "")
            ):
                # Un-sliced strips are not refused any more: they are cut
                # into pages on the quietest rows, then judged again.
                pages, sliced = await asyncio.to_thread(
                    page_quality.slice_strips, pages
                )
                quality = await asyncio.to_thread(
                    self._assess_downloaded_pages,
                    str(manga["id"]),
                    pages,
                    chapter.get("chapter"),
                )
                quality = {**quality, "sliced_strips": sliced}
                evidence["pages"] = quality
            if quality["verdict"] == page_quality.DEGRADED:
                verdict = self._settle_degraded_download(job, manga, chapter, quality)
                if verdict is None:
                    raise DegradedPagesError(
                        f"{chapter.get('source_name') or chapter.get('provider')} "
                        f"{quality['reason']}"
                    )
                quality = verdict
                evidence["pages"] = quality

            self.database.update_job(
                job_id,
                status="packaging",
                progress=0.76,
                message="Creating CBZ and ComicInfo.xml",
                language_evidence=evidence,
            )
            cbz_path = work_dir / chapter_filename(manga, chapter, chapter["language"])
            _path, archive_info = await asyncio.to_thread(
                package_cbz_validated, cbz_path, pages, manga, chapter
            )
            evidence["archive"] = archive_info
            cbz_bytes = _path.stat().st_size

            self.database.update_job(
                job_id,
                status="importing",
                progress=0.88,
                message="Importing into manga library",
                language_evidence=evidence,
            )
            destination = self._confined_library_path(
                Path(job["planned_path"]), self._series_root(manga)
            )
            superseded = str(job.get("supersedes_chapter_id") or "")
            async with self._mutation_lock:
                self.assert_mutations_allowed()
                destination = await self._finish_import_thread(
                    self._publish_download_import_locked,
                    str(chapter["id"]),
                    cbz_path,
                    destination,
                    str(archive_info["sha256"]),
                    superseded or None,
                )

            self.clear_local_fault()
            komga_result = await self._sync_imported_path_with_komga(destination)
            evidence["komga"] = komga_result
            # One good import proves the source works on this series again,
            # and feeds the perennial ranking with the measured speed.
            self.database.clear_source_failures(
                str(chapter["manga_id"]), _release_source_key(chapter)
            )
            self.database.record_source_health(
                _release_source_key(chapter),
                ok=True,
                bytes_downloaded=cbz_bytes,
                seconds=max(0.001, download_seconds),
            )
            # Only a chapter that was accepted feeds the baseline, so a series
            # can never be talked into thinking fragments are its normal size.
            self.database.record_page_quality(
                str(manga["id"]),
                str(chapter["id"]),
                verdict=str(quality["verdict"]),
                assessment=quality,
                library_sha256=str(archive_info["sha256"]),
            )
            async with self._mutation_lock:
                # The file and chapter snapshot are already published. Completing
                # the job is an operational transition, not a new mutation.
                self.database.update_job(
                    job_id,
                    status="completed",
                    progress=1.0,
                    message=(
                        "Download imported; Komga sync pending"
                        if komga_result.get("sync_pending")
                        else "Download imported successfully"
                    ),
                    result_path=destination,
                    language_evidence=evidence,
                )
            await self.notifier.chapter_imported(
                {**manga, "metadata": canonical}, chapter
            )
        except RecoveryBlocked:
            async with self._mutation_lock:
                self.database.update_job(
                    job_id,
                    status="queued",
                    progress=0.0,
                    message="Paused for deletion recovery",
                )
        except Exception as raised:  # noqa: BLE001 - persist every worker failure
            exc = self.blame_full_folder(raised, str(manga["id"]))
            failure_detail = redact_secrets(failure_text(exc))
            scope = failure_scope(exc)
            if scope != LOCAL and isinstance(
                exc, (ProviderUnavailableError, ProviderRequestError, httpx.HTTPError)
            ):
                self.database.record_source_circuit(
                    source_gate_key(
                        chapter.get("provider"),
                        chapter.get("source_url"),
                        chapter.get("source_name"),
                    ),
                    error=type(exc).__name__,
                    detail=failure_detail,
                )
            failed_detail: str | None = None
            try:
                published_state = (
                    await asyncio.to_thread(
                        self._published_import_matches_persisted_hash,
                        job_id,
                        destination,
                    )
                    if destination is not None
                    else False
                )
                async with self._mutation_lock:
                    # Once claimed, a job must always leave an active status.
                    # This operational terminal transition is allowed even when
                    # recovery became blocked while the provider was running.
                    if isinstance(exc, LibraryRootUnavailable):
                        self._wait_for_folder(job_id, exc)
                        retain_download_pages = True
                    elif scope == LOCAL and pauses_downloads(exc):
                        # Disk full, library gone, database locked: every job
                        # would fail the same way. Wait for this host instead.
                        self.note_local_fault(exc)
                        self.database.update_job(
                            job_id,
                            status="queued",
                            progress=0.0,
                            failure_code=type(exc).__name__,
                            message=f"Waiting for this host: {failure_detail}"[:500],
                        )
                        retain_download_pages = True
                    elif published_state is not False or (
                        scope == LOCAL and not needs_person(exc)
                    ):
                        published = published_state is not False
                        if local_attempt < self.LOCAL_ATTEMPTS:
                            self.database.update_job(
                                job_id,
                                status="queued",
                                progress=0.0,
                                retry_count=local_attempt,
                                next_retry_at=datetime.now(UTC).timestamp()
                                + min(
                                    self.LOCAL_PAUSE_LIMIT,
                                    self.LOCAL_PAUSE_SECONDS * 2 ** (local_attempt - 1),
                                ),
                                failure_code=type(exc).__name__,
                                failure_scope=LOCAL,
                                message=(
                                    "Paused for imported-file recovery: "
                                    if published
                                    else "Local fault, retrying: "
                                )
                                + failure_detail,
                            )
                            retain_download_pages = not published
                        else:
                            failed_detail = (
                                "Needs review: the new file is in the library, but "
                                "its import cannot be finished: "
                                if published
                                else "Needs review: "
                            ) + failure_detail
                    elif scope == LOCAL:
                        failed_detail = f"Needs review: {failure_detail}"
                    elif scope == SERVICE and (
                        transient_attempt <= self.TRANSIENT_RETRIES
                    ):
                        # Retry a temporary engine or page-transfer failure
                        # within the existing bound, retaining verified pages.
                        self.database.update_job(
                            job_id,
                            status="queued",
                            progress=0.0,
                            retry_count=transient_attempt,
                            next_retry_at=datetime.now(UTC).timestamp()
                            + min(
                                600,
                                self.TRANSIENT_PAUSE_SECONDS
                                * 2 ** (transient_attempt - 1),
                            ),
                            failure_code=type(exc).__name__,
                            failure_scope=SERVICE,
                            message=(
                                f"Source unreachable (attempt {transient_attempt}/{self.TRANSIENT_RETRIES}), "
                                f"retrying: {failure_detail}"
                            )[:500],
                        )
                        retain_download_pages = True
                    else:
                        failed_detail = failure_detail
                    if failed_detail is not None:
                        self.database.update_job(
                            job_id,
                            status="failed",
                            failure_code=type(exc).__name__,
                            failure_scope=(
                                scope if scope in {SERVICE, RELEASE} else REVIEW
                            )
                            if published_state is False
                            else REVIEW,
                            next_retry_at=0,
                            message=failed_detail,
                        )
            except KeyError:
                # Deletion is allowed to remove queued history. A defensive
                # no-op keeps a stale worker ID from killing the worker task.
                failed_detail = None
            if failed_detail is not None:
                await self.notifier.job_failed(manga["title"], failed_detail)
        finally:
            if work_dir and work_dir.exists() and not retain_download_pages:
                await asyncio.to_thread(shutil.rmtree, work_dir, ignore_errors=True)

    async def _complete_recovered_import(
        self,
        job_id: int,
        job: dict[str, Any],
        chapter: dict[str, Any],
        destination: Path,
    ) -> None:
        evidence = dict(job.get("language_evidence") or {})
        archive_evidence = evidence.get("archive")
        expected_hash = (
            archive_evidence.get("sha256")
            if isinstance(archive_evidence, dict)
            else None
        )
        if (
            not isinstance(expected_hash, str)
            or len(expected_hash) != 64
            or any(character not in "0123456789abcdef" for character in expected_hash)
        ):
            raise FileExistsError(
                "Refusing existing library file without persisted archive hash: "
                f"{destination}"
            )
        archive_info = await asyncio.to_thread(validate_cbz, destination)
        if archive_info["sha256"] != expected_hash:
            raise FileExistsError(
                "Refusing existing library file whose hash differs from the "
                f"persisted import: {destination}"
            )
        evidence["archive"] = archive_info
        evidence["recovery"] = {
            "recovered_existing_import": True,
            "sha256_verified": True,
        }
        try:
            await asyncio.to_thread(fsync_directory, destination.parent)
        except OSError as exc:
            raise ImportDurabilityError(
                "Recovered library file exists but directory durability could not "
                f"be confirmed: {destination}"
            ) from exc
        async with self._mutation_lock:
            self.assert_mutations_allowed()
            destination = await self._finish_import_thread(
                self._recover_download_import_locked,
                job_id,
                str(chapter["id"]),
                destination,
                str(archive_info["sha256"]),
                evidence,
                str(job.get("supersedes_chapter_id") or "") or None,
            )

        self.clear_local_fault()
        komga_result = await self._sync_imported_path_with_komga(destination)
        evidence["komga"] = komga_result
        async with self._mutation_lock:
            self.database.update_job(
                job_id,
                status="completed",
                progress=1.0,
                message=(
                    "Recovered import; Komga sync pending"
                    if komga_result.get("sync_pending")
                    else "Recovered imported file"
                ),
                result_path=destination,
                language_evidence=evidence,
            )
        manga = self.database.get_manga(str(job["manga_id"]))
        record = self.database.get_series_metadata(str(manga["id"])) or {}
        await self.notifier.chapter_imported(
            {**manga, "metadata": record.get("data") or {}}, chapter
        )

    def _published_import_matches_persisted_hash(
        self, job_id: int, destination: Path
    ) -> bool | None:
        try:
            root = self._root_holding(destination)
        except LibraryUnavailable:
            return None
        try:
            candidate = self._confined_library_path(destination, root)
            job = self.database.get_job(job_id)
            planned = self._recorded_library_path(str(job["planned_path"]), root)
        except (KeyError, TypeError, UnsafeLibraryPath, ValueError):
            return False
        if candidate != planned or not candidate.exists():
            return False
        archive_evidence = (job.get("language_evidence") or {}).get("archive")
        expected_hash = (
            archive_evidence.get("sha256")
            if isinstance(archive_evidence, dict)
            else None
        )
        if (
            not isinstance(expected_hash, str)
            or len(expected_hash) != 64
            or any(character not in "0123456789abcdef" for character in expected_hash)
        ):
            return False
        try:
            actual_hash = validate_cbz(candidate)["sha256"]
        except OSError:
            return None
        except Exception:  # noqa: BLE001 - invalid archive is a deterministic mismatch
            return False
        return actual_hash == expected_hash
