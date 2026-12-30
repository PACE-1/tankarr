from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
import uuid
from contextlib import nullcontext, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import httpx

from tankarr.chapter_mapping import canonical_number
from tankarr.database import LANGUAGE_QUESTION, Database, local_release_identity
from tankarr.error_text import failure_text
from tankarr.failures import (
    LOCAL,
    SERVICE,
    LibraryRootUnavailable,
    failure_scope,
    pauses_downloads,
    sabnzbd_local_fault,
)
from tankarr.importer import (
    LanguageReviewRequired,
    LibraryImporter,
    TorrentImportAmbiguous,
)
from tankarr.internet_archive import PROTOCOL as DIRECT_PROTOCOL
from tankarr.internet_archive import PROVIDER_NAME as DIRECT_PROVIDER
from tankarr.library_roots import LibraryRoots
from tankarr.metadata.service import MetadataService
from tankarr.prowlarr import DISCARD_LIMIT, ProwlarrClient
from tankarr.qbittorrent import QBitTorrentClient, QBitTorrentError
from tankarr.redaction import redact_secrets
from tankarr.release_decision import decimal_number
from tankarr.release_kind import classify_release
from tankarr.release_upgrade import Held, slot_owner
from tankarr.sabnzbd import SABnzbdError, SABnzbdNoJobId
from tankarr.search_memo import current_memo
from tankarr.search_quota import searching_by_hand
from tankarr.series_category import slot_label
from tankarr.series_unit import is_volume_release, normalize_series_unit
from tankarr.service import ExternalImportConflict, TankarrService
from tankarr.source_circuit import source_outage
from tankarr.torrent_sources import ADOPTED_PROVIDER, TORRENT_IMPORT_PROVIDERS
from tankarr.torrent_utils import cap_per_protocol, release_number_hints, spelled_out

if TYPE_CHECKING:
    from tankarr.pending_releases import PendingReleases

POLLABLE_STATUSES = (
    "adding",
    "queued",
    "downloading",
    "checking",
    "completed",
    "importing",
)
COMPLETE_QBIT_STATES = frozenset(
    {
        "uploading",
        "stalledup",
        "queuedup",
        "pausedup",
        "stoppedup",
        "forcedup",
        "checkingup",
    }
)
CHECKING_QBIT_STATES = frozenset({"checkingdl", "checkingup", "checkingresumedata"})
# A batched qBittorrent answer is reused within one pass for this long.
TORRENT_STATE_MAX_AGE_SECONDS = 5.0
#: How long one archive.org answer for a title is reused.
DIRECT_ANSWER_SECONDS = 600.0
# Seeding cleanup visits retained torrents in groups of this size.
SEEDED_CLEANUP_BATCH = 200
# qBittorrent pauses/stops a finished torrent once its ratio or seeding-time
# limits are reached: that is "seeding done" for the remove_when_seeded action.
SEEDED_QBIT_STATES = frozenset({"pausedup", "stoppedup"})
ORPHAN_SWEEP_INTERVAL_SECONDS = 3600.0
REMOVED_EXTERNALLY = "Removed from qBittorrent outside Tankarr; pick another release or Retry to add it again"
FAILED_QBIT_STATES = frozenset({"error", "missingfiles", "unknown"})
# Still fetching the torrent's metadata from the swarm: nothing has been
# downloaded and nothing can be until a peer answers.
METADATA_QBIT_STATES = frozenset({"metadl", "forcedmetadl"})
DISCOVERY_SERIES_ID = "__add_new__"


logger = logging.getLogger(__name__)

NOT_REPLACEABLE = (
    "The file in the library did not come from an indexer release, so a download "
    "cannot replace it. Delete the file first, then search again"
)


class ForeignTorrentError(QBitTorrentError):
    """The client holds this torrent for somebody else."""


# How long the reader waits to be told of new books until their metadata is in.
READER_WAIT_SECONDS = 120.0


def _handover_scope(exc: Exception) -> str:
    """Whose fault a release that never reached its client is.

    An unreachable client or indexer is no verdict on the release. A reference
    whose hash or address does not match, and a torrent the user keeps
    elsewhere, are.
    """

    if isinstance(exc, (ValueError, ForeignTorrentError)):
        return ""
    return LOCAL if failure_scope(exc) == LOCAL else SERVICE


def _handover_unknown(exc: Exception) -> bool:
    """SABnzbd may have taken the NZB although its answer never arrived.

    Another try could download it twice, so that is left to the operator.
    """

    cause = exc.__context__
    return isinstance(exc, SABnzbdNoJobId) or (
        isinstance(cause, httpx.TransportError)
        and not isinstance(
            cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
        )
    )


def _answer_for(answer: dict[str, Any], download_ref: bool) -> dict[str, Any]:
    """The answer to one caller, without the download references unless trusted."""

    if download_ref:
        return answer
    return {
        **answer,
        "results": [
            {key: value for key, value in release.items() if key != "download_ref"}
            for release in answer["results"]
        ],
    }


class _TorrentStates:
    """qBittorrent's view of a pass's torrents, asked once for all of them.

    Polling used to send one /torrents/info request per torrent, every pass.
    The first lookup fetches every hash the pass still has to visit in one
    batched request; once that answer is older than ``max_age`` (a long
    import ran in between) the next lookup fetches the remaining hashes again,
    so a torrent is never judged on a much older state than before. A failed
    fetch raises to the caller like a single lookup did, and the next lookup
    tries again.
    """

    def __init__(
        self,
        client: Any,
        hashes: list[str],
        *,
        max_age: float = TORRENT_STATE_MAX_AGE_SECONDS,
    ):
        self.client = client
        self.hashes = list(dict.fromkeys(str(value).casefold() for value in hashes))
        self.visited: set[str] = set()
        self.max_age = max_age
        self.found: dict[str, list[dict[str, Any]]] | None = None
        self.fetched_at = 0.0

    async def get(self, info_hash: str) -> dict[str, Any] | None:
        key = str(info_hash).casefold()
        if self.found is None or time.monotonic() - self.fetched_at > self.max_age:
            remaining = [
                value
                for value in self.hashes
                if value not in self.visited and value != key
            ]
            self.found = await self.client.torrents_info([key, *remaining])
            self.fetched_at = time.monotonic()
        self.visited.add(key)
        matches = self.found.get(key) or []
        if len(matches) > 1:
            raise QBitTorrentError("qBittorrent returned a duplicate torrent hash")
        return matches[0] if matches else None


class TorrentManager:
    """Coordinate indexer releases through qBittorrent and library import."""

    def __init__(
        self,
        database: Database,
        service: TankarrService,
        importer: LibraryImporter,
        metadata: MetadataService,
        prowlarr: ProwlarrClient,
        qbittorrent: QBitTorrentClient,
        sabnzbd: Any = None,
        internet_archive: Any = None,
    ):
        self.database = database
        self.service = service
        self.importer = importer
        self.metadata = metadata
        self.prowlarr = prowlarr
        self.qbittorrent = qbittorrent
        self.sabnzbd = sabnzbd
        self.internet_archive = internet_archive
        # Direct downloads Tankarr performs itself, by job id.
        self._direct_tasks: dict[int, asyncio.Task[None]] = {}
        # What an import leaves to do, outside the lock: the catalogues can
        # take minutes to answer, and no other download may wait for them.
        self._enriching: dict[str, asyncio.Task[None]] = {}
        self._enrich_again: set[str] = set()
        self._reader_task: asyncio.Task[None] | None = None
        self._reader_due = False
        #: When the pass over the downloads that is running now began.
        self.pass_started_at: datetime | None = None
        self.task: asyncio.Task[None] | None = None
        self._stopping = False
        self.last_poll_at: str | None = None
        self.last_error: str | None = None
        self.last_orphan_sweep: dict[str, Any] | None = None
        self._last_orphan_sweep_at: float | None = None
        self._operation_lock = asyncio.Lock()
        # Jobs whose release is on its way to the client: the client does not
        # know them yet, which is no news for the poll.
        self._handing_over: set[int] = set()
        # Jobs seen without progress since the start: time off does not count.
        self._stalled_jobs: set[int] = set()
        #: Set by the application: what lets new releases wait for better ones.
        self.pending: PendingReleases | None = None
        self._release_cache: dict[
            tuple[str, str, str], tuple[float, dict[str, Any]]
        ] = {}
        #: archive.org answers by work title, whatever the query: one answer
        #: serves every issue of a comic searched in one pass.
        self._direct_answers: dict[str, tuple[float, int, list[Any]]] = {}

    async def _direct_search(self, title: str, limit: int) -> list[Any]:
        """archive.org's books for a title, asked at most once in ten minutes."""

        key = title.casefold()
        now = time.monotonic()
        remembered = self._direct_answers.get(key)
        if (
            remembered is not None
            and now - remembered[0] < DIRECT_ANSWER_SECONDS
            and (remembered[1] >= limit or len(remembered[2]) < remembered[1])
        ):
            return remembered[2][:limit]
        batch = await self.internet_archive.search(title, "en", limit=limit)
        for stale in [
            item
            for item, (at, _limit, _batch) in self._direct_answers.items()
            if now - at >= DIRECT_ANSWER_SECONDS
        ]:
            del self._direct_answers[stale]
        self._direct_answers[key] = (now, limit, batch)
        return batch

    @property
    def settings(self):
        return self.service.settings

    @property
    def direct_available(self) -> bool:
        return bool(
            self.internet_archive is not None
            and getattr(self.internet_archive, "enabled", False)
        )

    @property
    def direct_download_dir(self) -> Path:
        root = getattr(self.settings, "data_dir", None)
        if root is None:
            raise RuntimeError("Direct downloads need a data directory")
        return Path(root) / "direct-downloads"

    @staticmethod
    def _is_direct(job: dict[str, Any]) -> bool:
        return str(job.get("protocol") or "torrent") == DIRECT_PROTOCOL

    async def start(self) -> None:
        if self.task is not None and not self.task.done():
            return
        self._stopping = False
        self.task = asyncio.create_task(self._run(), name="tankarr-torrent-monitor")

    async def stop(self) -> None:
        self._stopping = True
        try:
            if self.task is not None:
                self.task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.task
                self.task = None
        finally:
            tasks = [*self._direct_tasks.values(), *self._enriching.values()]
            if self._reader_task is not None:
                tasks.append(self._reader_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._direct_tasks.clear()

    async def _run(self) -> None:
        while True:
            self.pass_started_at = datetime.now(UTC)
            try:
                await self.poll_once()
                self.last_error = None
            except Exception as exc:  # noqa: BLE001 - durable jobs remain retryable
                self.last_error = redact_secrets(failure_text(exc))[:500]
            finally:
                self.pass_started_at = None
            loop_now = asyncio.get_running_loop().time()
            if (
                self._last_orphan_sweep_at is None
                or loop_now - self._last_orphan_sweep_at
                >= ORPHAN_SWEEP_INTERVAL_SECONDS
            ):
                self._last_orphan_sweep_at = loop_now
                try:
                    await self.sweep_orphans()
                except Exception as exc:  # noqa: BLE001 - next hour retries
                    self.last_orphan_sweep = {
                        "at": datetime.now(UTC).isoformat(),
                        "error": redact_secrets(failure_text(exc))[:300],
                    }
            await asyncio.sleep(self.settings.torrent_poll_interval_seconds)

    @property
    def completed_action(self) -> str:
        return str(getattr(self.settings, "torrent_completed_action", "seed") or "seed")

    async def _remove_from_client(
        self, job: dict[str, Any], note: str
    ) -> dict[str, Any]:
        evidence = job.get("language_evidence") or {}
        delete_files = not (evidence.get("import_decisions") or {}).get("skipped")
        if str(job.get("protocol") or "torrent") == "usenet":
            if self.sabnzbd is not None and job.get("client_id"):
                await self.sabnzbd.delete(
                    str(job["client_id"]), delete_files=delete_files
                )
        else:
            await self.qbittorrent.delete_torrent(
                job["info_hash"], delete_files=delete_files
            )
        return self.database.update_torrent_download(
            job["id"],
            qbit_state="removed",
            message=f"{job.get('message') or 'Imported'} · {note}",
        )

    async def _finish_seeded(self) -> int:
        """remove_when_seeded: drop imported or refused torrents
        qBittorrent has paused at its ratio/time limits.
        Nothing happens under the other actions.
        """

        if self.completed_action != "remove_when_seeded":
            return 0
        removed = 0
        batch: list[dict[str, Any]] = []
        for job in self.database.iter_torrent_cleanup():
            if str(job.get("qbit_state") or "").casefold() == "removed":
                continue
            if (job.get("language_evidence") or {}).get("translation_request"):
                translations = getattr(self, "translations", None)
                if translations is None or not translations.can_finish_source(job):
                    continue
            if str(job.get("protocol") or "torrent") in {"usenet", DIRECT_PROTOCOL}:
                continue
            batch.append(job)
            if len(batch) >= SEEDED_CLEANUP_BATCH:
                removed += await self._finish_seeded_batch(batch)
                batch = []
        if batch:
            removed += await self._finish_seeded_batch(batch)
        return removed

    async def _finish_seeded_batch(self, jobs: list[dict[str, Any]]) -> int:
        removed = 0
        states = _TorrentStates(self.qbittorrent, [job["info_hash"] for job in jobs])
        for job in jobs:
            try:
                current = await states.get(job["info_hash"])
                if current is None:
                    self.database.update_torrent_download(
                        job["id"], qbit_state="removed"
                    )
                    continue
                self._assert_managed_category(job, current)
                if str(current.get("state") or "").casefold() in SEEDED_QBIT_STATES:
                    await self._remove_from_client(
                        job, "seeding finished, removed from qBittorrent"
                    )
                    removed += 1
            except QBitTorrentError as exc:
                self.database.update_torrent_download(
                    job["id"], message=redact_secrets(str(exc))[:500]
                )
        return removed

    async def _recycle_rejected_payload(self, job: dict[str, Any]) -> dict[str, Any]:
        """Detach a refused grab without deleting bytes, then retain its payload."""
        from tankarr.download_recycle import recycle_payload

        self.service.assert_mutations_allowed()
        try:
            if not job.get("content_path"):
                raise ValueError("The rejected download has no recorded payload path")
            content = Path(str(job["content_path"]))
            if self._is_direct(job):
                root = self.direct_download_dir
                content = root / str(job["id"])
            else:
                key = (
                    "usenet_download_dir"
                    if job.get("protocol") == "usenet"
                    else "torrent_download_dir"
                )
                configured = getattr(self.settings, key, None)
                if configured is None:
                    raise ValueError("The download mount is not configured")
                root = Path(configured)
            resolved = content.resolve()
            resolved_root = root.resolve()
            if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
                raise ValueError("The payload is outside its configured download mount")
            library = getattr(self.settings, "library_dir", None)
            folders = [
                root.path
                for root in LibraryRoots(self.settings, self.database).additional()
            ]
            if library is not None:
                folders.append(Path(library))
            for folder in folders:
                library = folder.resolve()
                if resolved.is_relative_to(library) or library.is_relative_to(resolved):
                    raise ValueError("A download payload cannot contain library files")
            with self.database.connect() as connection:
                references = connection.execute(
                    "SELECT id, qbit_state, content_path FROM torrent_download "
                    "WHERE content_path IS NOT NULL AND content_path <> ''"
                ).fetchall()
            for reference in references:
                other = dict(reference)
                if other["id"] == job["id"] or other.get("qbit_state") == "removed":
                    continue
                if other.get("content_path"):
                    other_path = Path(str(other["content_path"])).resolve()
                    if resolved.is_relative_to(other_path) or other_path.is_relative_to(
                        resolved
                    ):
                        raise ValueError(
                            "Another download still references this payload"
                        )
            if not os.access(resolved_root, os.W_OK):
                return await self._retire_on_read_only_mount(job)
            if not self._is_direct(job):
                if job.get("protocol") == "usenet":
                    if self.sabnzbd is None or not job.get("client_id"):
                        raise ValueError("The Usenet client is unavailable")
                    await self.sabnzbd.delete(str(job["client_id"]), delete_files=False)
                else:
                    await self.qbittorrent.delete_torrent(
                        job["info_hash"], delete_files=False
                    )
            result = await asyncio.to_thread(
                recycle_payload,
                root,
                content,
                int(job["id"]),
                attempt_key=(job.get("language_evidence") or {}).get(
                    "payload_retirement_key"
                ),
            )
            if result.get("source_recreated"):
                raise ValueError(
                    "A different payload appeared after this retirement; it was preserved"
                )
            evidence = dict(job.get("language_evidence") or {})
            evidence["retired_payload"] = result["path"]
            return self.database.update_torrent_download(
                job["id"],
                qbit_state="removed",
                language_evidence=evidence,
                message=f"{job.get('message') or 'Import refused'} · payload moved to the recycle bin",
            )
        except Exception as exc:  # noqa: BLE001 - client and storage failures retry durably
            logger.warning(
                "Rejected payload retirement pending for job %s: %s", job["id"], exc
            )
            return self.database.update_torrent_download(
                job["id"], qbit_state="recycle_pending"
            )

    async def _retire_on_read_only_mount(self, job: dict[str, Any]) -> dict[str, Any]:
        """Keep refused bytes for review when Tankarr cannot move them.

        An OCR refusal can be wrong, and a client may own other files under
        the same download directory. Deleting the client's data here can
        destroy usable books before an operator can inspect them.
        """

        note = "payload retained on the read-only download mount for review"
        evidence = dict(job.get("language_evidence") or {})
        evidence["retired_payload"] = str(job["content_path"])
        return self.database.update_torrent_download(
            job["id"],
            qbit_state="review_required",
            language_evidence=evidence,
            message=f"{job.get('message') or 'Import refused'} · {note}",
        )

    def _metadata_timed_out(self, job: dict[str, Any], current: dict[str, Any]) -> bool:
        if str(current.get("state") or "").casefold() not in METADATA_QBIT_STATES:
            return False
        if not job.get("metadata_since"):
            # A magnet can wait in qBittorrent's queue for hours before it
            # asks any peer: only the time spent asking counts.
            self.database.update_torrent_download(
                job["id"], metadata_since=datetime.now(UTC).isoformat()
            )
            return False
        started = datetime.fromisoformat(str(job["metadata_since"]))
        minutes = int(
            getattr(self.settings, "torrent_metadata_timeout_minutes", 30) or 30
        )
        return datetime.now(UTC) - started >= timedelta(minutes=minutes)

    def _stalled_out(self, job: dict[str, Any], current: dict[str, Any]) -> bool:
        """Whether a started torrent has gone without progress for too long."""

        minutes = int(getattr(self.settings, "torrent_stalled_timeout_minutes", 0) or 0)
        stalled = str(current.get("state") or "").casefold() == "stalleddl"
        if not stalled or float(current.get("progress") or 0) > float(
            job.get("progress") or 0
        ):
            self._stalled_jobs.discard(job["id"])
            if job.get("stalled_since"):
                self.database.update_torrent_download(job["id"], stalled_since="")
            return False
        if not job.get("stalled_since") or job["id"] not in self._stalled_jobs:
            self._stalled_jobs.add(job["id"])
            self.database.update_torrent_download(
                job["id"], stalled_since=datetime.now(UTC).isoformat()
            )
            return False
        started = datetime.fromisoformat(str(job["stalled_since"]))
        return minutes > 0 and datetime.now(UTC) - started >= timedelta(minutes=minutes)

    async def _abandon_metadata_stall(self, job: dict[str, Any]) -> dict[str, Any]:
        minutes = int(
            getattr(self.settings, "torrent_metadata_timeout_minutes", 30) or 30
        )
        return await self._abandon(
            job,
            f"No peer delivered the torrent metadata in {minutes} minutes",
            "metadata_timeout",
        )

    async def _abandon(
        self, job: dict[str, Any], reason: str, qbit_state: str
    ) -> dict[str, Any]:
        """Give up on a torrent that will not finish, so the slot moves on.

        The failed job keeps the hash: the hunt skips a release that already
        has a job, so the next search picks another candidate instead of
        re-adding the same dead swarm. Only the unfinished download is
        deleted; nothing of it was ever in the library.
        """

        try:
            await self.qbittorrent.delete_torrent(job["info_hash"], delete_files=True)
        except Exception as exc:  # noqa: BLE001 - the job fails either way
            logger.warning("Stalled torrent %s not removed: %s", job["info_hash"], exc)
        self.database.block_failed_release(job, reason)
        return self.database.update_torrent_download(
            job["id"],
            status="failed",
            qbit_state=qbit_state,
            message=(
                f"{reason}; "
                "the release was abandoned and the next candidate will be tried"
            ),
        )

    async def _refuse_import(self, job, content, message, *, evidence=None):
        """Fail the job with the refusal reason and apply the same
        torrent_completed_action an imported torrent gets: seed leaves the
        client entry and payload untouched for review, remove_when_seeded
        keeps a torrent seeding until _finish_seeded removes it at the share
        limits, and remove_after_import (plus remove_when_seeded for the
        protocols the seeding sweep cannot watch) detaches the client entry
        without deleting files and moves the payload to the recycle bin,
        where the retention days apply."""
        evidence = dict(
            evidence if evidence is not None else job.get("language_evidence") or {}
        )
        logger.warning(
            "Torrent import refused for job %s (%s): %s",
            job["id"],
            redact_secrets(str(job.get("title") or "")),
            redact_secrets(message),
        )
        # The slot stays Wanted, and the next copy of this release would be
        # refused for the same reason. A person can still grab it.
        self.database.block_failed_release(job, message)
        action = self.completed_action
        usenet = str(job.get("protocol") or "torrent") == "usenet"
        if action == "remove_when_seeded" and not usenet and not self._is_direct(job):
            # Keep the torrent seeding; the seeding sweep removes the client entry
            # and deletes the files once the share limits pause it.
            return self.database.update_torrent_download(
                job["id"],
                status="failed",
                progress=1,
                content_path=content,
                message=message,
                qbit_state="seeding",
                language_evidence=evidence,
            )
        if action == "seed":
            # The payload stays in the download folder and the row stays
            # visible for the operator's review.
            self.database.update_torrent_download(
                job["id"],
                status="failed",
                progress=1,
                content_path=content,
                message=message,
                language_evidence=evidence,
            )
            return self.database.update_torrent_download(
                job["id"], qbit_state="review_required"
            )
        # remove_after_import, plus remove_when_seeded for usenet/direct, the
        # protocols the seeding sweep cannot watch: detach the client entry
        # without deleting files and retire the payload to the recycle bin,
        # as a refusal did before the completed-action handling existed.
        # The seeding period is the retention window for seed and torrent
        # remove_when_seeded; the bin covers the actions with no seeding
        # window. A retirement that fails here stays recycle_pending and is
        # retried by the poll sweep.
        evidence["payload_retirement_key"] = uuid.uuid4().hex
        failed = self.database.update_torrent_download(
            job["id"],
            status="failed",
            progress=1,
            content_path=content,
            message=message,
            qbit_state="recycle_pending",
            language_evidence=evidence,
        )
        if self._is_direct(job):
            task = self._direct_tasks.pop(int(failed["id"]), None)
            if task is not None and not task.done():
                task.cancel()
        return await self._recycle_rejected_payload(failed)

    def _hold_for_language(
        self, job: dict[str, Any], content: Path, message: str, evidence: dict[str, Any]
    ) -> dict[str, Any]:
        """Ask a person which language the pages are in, and keep the download.

        OCR that finds no English is no proof of another language: a wordless
        or hand-lettered book reads the same as a scan in an alphabet the
        English model does not know. So nothing is imported, and nothing is
        refused either. The release is not blocklisted, its files stay whatever
        the completed action says, and its slots count as pending
        (``LANGUAGE_QUESTION``) until a person confirms or removes it.
        """

        logger.info(
            "Import of job %s (%s) waits for a person to confirm the language",
            job["id"],
            redact_secrets(str(job.get("title") or "")),
        )
        return self.database.update_torrent_download(
            job["id"],
            status="failed",
            progress=1,
            content_path=content,
            message=message,
            qbit_state="review_required",
            language_evidence={**evidence, LANGUAGE_QUESTION: True},
        )

    async def sweep_orphans(self) -> dict[str, Any]:
        """Remove Tankarr's own torrents in its category that no job references.

        A job Tankarr dropped (series deleted, chapter unmonitored, unit
        changed) can leave its torrent behind; after the grace period the
        torrent and its files go. Only hashes Tankarr itself handed to the
        client are candidates: a torrent another application or a person put
        in the same category is foreign, reported and never touched, and
        anything a job still references is kept.
        """

        if not self.qbittorrent.configured:
            return {"seen": 0, "removed": 0, "foreign": 0}
        grace_hours = int(
            getattr(self.settings, "torrent_orphan_grace_hours", 24) or 24
        )
        torrents = await self.qbittorrent.list_category_torrents()
        hashes = [str(item.get("hash") or "").casefold() for item in torrents]
        referenced = self.database.torrent_hashes_with_job(hashes)
        ours = self.database.torrent_hashes_added_by_tankarr(hashes)
        now = datetime.now(UTC).timestamp()
        removed: list[str] = []
        foreign: list[str] = []
        for item, info_hash in zip(torrents, hashes, strict=True):
            if not info_hash or info_hash in referenced:
                continue
            name = str(item.get("name") or info_hash)
            if info_hash not in ours:
                foreign.append(name)
                continue
            added_on = float(item.get("added_on") or 0)
            if added_on and now - added_on < grace_hours * 3600:
                continue
            await self.qbittorrent.delete_torrent(info_hash, delete_files=True)
            removed.append(name)
        self.last_orphan_sweep = {
            "at": datetime.now(UTC).isoformat(),
            "seen": len(torrents),
            "removed": len(removed),
            "names": removed[:20],
            "foreign": len(foreign),
            "foreign_names": sorted(foreign)[:20],
        }
        return {"seen": len(torrents), "removed": len(removed), "foreign": len(foreign)}

    async def foreign_torrents(self) -> list[dict[str, Any]]:
        """Torrents in Tankarr's category that no job references.

        A person who found a release on an indexer by hand may add it to the
        client in Tankarr's category; it appears here until it is adopted
        into a series or moved out of the category. Torrents Tankarr added
        itself and later dropped are left to the orphan sweep.
        """

        if not self.qbittorrent.configured:
            return []
        torrents = await self.qbittorrent.list_category_torrents()
        hashes = [str(item.get("hash") or "").casefold() for item in torrents]
        referenced = self.database.torrent_hashes_with_job(hashes)
        ours = self.database.torrent_hashes_added_by_tankarr(hashes)
        found: list[dict[str, Any]] = []
        for item, info_hash in zip(torrents, hashes, strict=True):
            if not info_hash or info_hash in referenced or info_hash in ours:
                continue
            volume, chapter = release_number_hints(str(item.get("name") or ""))
            found.append(
                {
                    "info_hash": info_hash,
                    "name": str(item.get("name") or info_hash),
                    "size_bytes": int(item.get("total_size") or item.get("size") or 0),
                    "progress": float(item.get("progress") or 0),
                    "state": str(item.get("state") or ""),
                    "added_on": int(item.get("added_on") or 0) or None,
                    "volume_hint": volume,
                    "chapter_hint": chapter,
                }
            )
        return sorted(found, key=lambda entry: entry["name"].casefold())

    async def adopt(self, info_hash: str, manga_id: str) -> dict[str, Any]:
        """Track a torrent a person added by hand as a download of a series.

        The torrent must already sit in Tankarr's category: the operator
        chooses what Tankarr may touch, Tankarr never moves torrents between
        categories. From here the job follows the usual path: progress in
        Activity, the import checks and the completed-torrent action.
        """

        self.service.assert_mutations_allowed()
        if not self.qbittorrent.configured:
            raise ValueError("qBittorrent is not configured")
        normalized = str(info_hash or "").strip().casefold()
        if len(normalized) != 40 or any(
            character not in "0123456789abcdef" for character in normalized
        ):
            raise ValueError("Enter the torrent's 40-character info hash")
        manga = self.database.get_manga(manga_id)
        if manga["preferred_language"] != "en":
            raise ValueError(
                "Adopted torrents import into series with the English language profile"
            )
        async with self._operation_lock:
            if self.database.torrent_hashes_with_job([normalized]):
                raise ValueError("Tankarr already tracks this torrent")
            current = await self.qbittorrent.torrent_info(normalized)
            if current is None:
                raise ValueError("qBittorrent does not have this torrent")
            if str(current.get("category") or "") != self.settings.qbittorrent_category:
                raise ValueError(
                    "Move the torrent to the "
                    f"{self.settings.qbittorrent_category!r} category in "
                    "qBittorrent first"
                )
            # The title comes from the client, never from the request: the
            # hash in the URL is only an identifier.
            name = str(current.get("name") or "").strip() or "Unnamed torrent"
            volume, chapter = release_number_hints(name)
            job = self.database.create_torrent_download(
                manga_id,
                {
                    "id": normalized,
                    "provider": ADOPTED_PROVIDER,
                    "title": name,
                    "language": "en",
                    "category": "Added to qBittorrent by hand",
                    "size_bytes": int(
                        current.get("total_size") or current.get("size") or 0
                    ),
                    "info_hash": normalized,
                    "publish_at": None,
                    "source_url": "",
                    "torrent_url": "",
                    "volume": volume,
                    "chapter": chapter,
                },
            )
            sweep = self.last_orphan_sweep
            if sweep and sweep.get("foreign"):
                # The health alert counts foreign torrents from the last
                # sweep; this one is no longer foreign.
                names = [
                    item for item in sweep.get("foreign_names") or [] if item != name
                ]
                sweep["foreign"] = max(0, int(sweep["foreign"]) - 1)
                sweep["foreign_names"] = names
            return self._record_qbit_state(job, current)

    def status(self) -> dict[str, Any]:
        source_status = {
            "prowlarr": bool(self.prowlarr.enabled and self.prowlarr.configured),
            DIRECT_PROVIDER: self.direct_available,
        }
        configured = bool(
            (source_status["prowlarr"] and self.qbittorrent.configured)
            or source_status[DIRECT_PROVIDER]
        )
        active = self.database.count_torrent_downloads(statuses=POLLABLE_STATUSES)
        review = self.database.count_torrent_downloads(statuses=("review",))
        return {
            "enabled": any(source_status.values()),
            "configured": configured,
            "sources": source_status,
            "running": bool(self.task is not None and not self.task.done()),
            "import_mount": self.qbittorrent.import_ready,
            "category": self.settings.qbittorrent_category,
            "active": active,
            "review": review,
            "completed_action": self.completed_action,
            "sabnzbd_configured": bool(
                self.sabnzbd is not None and self.sabnzbd.configured
            ),
            "orphan_sweep": self.last_orphan_sweep,
            "last_poll_at": self.last_poll_at,
            "last_error": self.last_error,
        }

    async def search(
        self,
        manga_id: str,
        query: str | None = None,
        *,
        limit: int = 50,
        _include_download_ref: bool = False,
        sources: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Search the release sources for one series.

        ``_include_download_ref`` keeps the resolved download reference on
        each result instead of stripping it for the browser. Only a trusted
        internal caller (the volume-pack hunter, which persists results
        into a review a human may accept later) may set it; the public
        ``/torrent-search`` route never does.

        ``sources`` narrows the pass: the chapter rung of the Wanted recovery
        asks the indexers only, because archive.org holds whole books and is
        asked at most once per second - never for a chapter at a time.
        """
        manga = self.database.get_manga(manga_id)
        if manga["preferred_language"] != "en":
            raise ValueError(
                "Torrent import currently requires a series configured in English"
            )
        search_query = spelled_out(query or manga["title"])
        wanted_sources = set(sources or ("prowlarr", DIRECT_PROVIDER))
        prowlarr_available = bool(
            "prowlarr" in wanted_sources
            and self.prowlarr.enabled
            and self.prowlarr.configured
        )
        direct_available = bool(
            DIRECT_PROVIDER in wanted_sources and self.direct_available
        )
        if not prowlarr_available and not direct_available:
            raise ValueError(
                "Enable and configure Prowlarr, or Internet Archive, in Settings"
            )
        memo = current_memo()
        memo_key = (
            manga_id,
            search_query.casefold(),
            limit,
            prowlarr_available,
            direct_available,
        )
        if memo is not None:
            remembered = memo.recall(memo_key)
            if remembered is not None:
                return _answer_for(remembered, _include_download_ref)
            memo.queries += int(prowlarr_available)
        errors: list[dict[str, str]] = []
        candidates: list[dict[str, Any]] = []
        source_counts: dict[str, int] = {}
        discarded: dict[str, int] = {}
        received = 0
        complete: bool | None = True
        failed_sources = 0

        async def search_source(source: str) -> list[dict[str, Any]]:
            nonlocal received, complete, failed_sources
            try:
                if source == DIRECT_PROVIDER:
                    # The archive is asked by identity, not by the indexer
                    # phrasing: the work's own title, once per pass.
                    batch = await self._direct_search(str(manga["title"]), limit)
                else:
                    batch = await self.prowlarr.search(search_query, "en", limit=limit)
            except Exception as exc:  # noqa: BLE001 - fall back to the next source
                errors.append(
                    {
                        "provider": source,
                        "error": redact_secrets(failure_text(exc))[:500],
                    }
                )
                source_counts[source] = 0
                failed_sources += 1
                return []
            for reason, count in getattr(batch, "discarded", {}).items():
                discarded[reason] = discarded.get(reason, 0) + count
            received += getattr(batch, "received", len(batch))
            if source != DIRECT_PROVIDER:
                complete = getattr(batch, "complete", None)
            for indexer in getattr(batch, "unavailable", []):
                errors.append(
                    {
                        "provider": source,
                        "error": f"{indexer} is unavailable in Prowlarr; its "
                        "results are missing",
                    }
                )
            normalized: list[dict[str, Any]] = []
            for item in batch:
                normalized.append(dict(item))
            source_counts[source] = len(normalized)
            return normalized

        if prowlarr_available:
            candidates.extend(await search_source("prowlarr"))
        if direct_available:
            candidates.extend(await search_source(DIRECT_PROVIDER))
        if memo is not None and errors:
            memo.failed = True
        if not candidates and failed_sources == len(source_counts):
            raise RuntimeError("; ".join(item["error"] for item in errors))

        by_hash: dict[str, dict[str, Any]] = {}
        for release in candidates:
            info_hash = str(release["info_hash"])
            current = by_hash.get(info_hash)
            if current is None or (
                release["provider"] == "prowlarr" and current["provider"] != "prowlarr"
            ):
                by_hash[info_hash] = release
        releases = list(by_hash.values())
        self.prepare(manga_id, releases)
        releases.sort(
            key=lambda item: (
                int(item["match_score"]),
                int(item["seeders"]),
                int(item["downloads"]),
            ),
            reverse=True,
        )
        kept = cap_per_protocol(releases, max(1, min(limit, 75)))
        if len(kept) < len(releases):
            discarded[DISCARD_LIMIT] = (
                discarded.get(DISCARD_LIMIT, 0) + len(releases) - len(kept)
            )
        releases = kept
        answer = {
            "provider": "aggregate",
            "providers": source_counts,
            "errors": errors,
            "query": search_query,
            "discarded": discarded,
            "received": received,
            "complete": complete,
            "results": list(releases),
        }
        if memo is not None and not errors:
            memo.remember(memo_key, answer)
        return _answer_for(answer, _include_download_ref)

    def prepare(
        self, manga_id: str, releases: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Make found releases grabbable, and attach what became of them before."""

        now = asyncio.get_running_loop().time()
        existing = self.database.torrent_search_history(
            manga_id, [str(release["info_hash"]) for release in releases]
        )
        blocked = self.database.failed_release_blocks(
            release
            for release in releases
            if str(release["info_hash"]).casefold() not in existing
        )
        dropped = self.pending.dropped(manga_id) if self.pending else frozenset()
        for release in releases:
            block = blocked.get(str(release["info_hash"]).casefold())
            # Automatic grabs skip a blocklisted release; interactive search
            # still lists it, and grabbing it by hand is the operator's call.
            release["blocklisted"] = (
                {"reason": block["reason"], "created_at": block["created_at"]}
                if block
                else None
            )
            release["dropped"] = str(release["info_hash"]) in dropped
            self._release_cache[(manga_id, release["provider"], release["id"])] = (
                now,
                dict(release),
            )
            release["download"] = existing.get(str(release["info_hash"]).casefold())
        self._expire_release_cache(now)
        return releases

    async def discover(
        self, query: str, language: str, *, limit: int = 50
    ) -> dict[str, Any]:
        """Search Prowlarr before a series exists and retain opaque grab data.

        The public response never contains Prowlarr's authenticated download
        reference. A user must subsequently associate one cached release with a
        canonical Tankarr series before it can be handed to qBittorrent.
        """

        normalized_language = str(language or "").strip().casefold()
        if normalized_language != "en":
            raise ValueError(
                "Prowlarr discovery currently requires English so the imported "
                "release can be verified with OCR"
            )
        normalized_query = " ".join(str(query or "").split()).strip()
        if len(normalized_query) < 2 or len(normalized_query) > 200:
            raise ValueError("Prowlarr search query must contain 2 to 200 characters")
        if not self.prowlarr.enabled or not self.prowlarr.configured:
            raise ValueError("Enable and configure Prowlarr in Settings")

        with searching_by_hand():
            releases = await self.prowlarr.search(
                normalized_query, normalized_language, limit=limit
            )
        now = asyncio.get_running_loop().time()
        for release in releases:
            self._release_cache[
                (DISCOVERY_SERIES_ID, str(release["provider"]), str(release["id"]))
            ] = (now, dict(release))
        self._expire_release_cache(now)
        return {
            "provider": "aggregate",
            "providers": {"prowlarr": len(releases)},
            "errors": [
                {
                    "provider": "prowlarr",
                    "error": f"{indexer} is unavailable in Prowlarr; its results "
                    "are missing",
                }
                for indexer in getattr(releases, "unavailable", [])
            ],
            "query": normalized_query,
            "discarded": getattr(releases, "discarded", {}),
            "results": [
                {key: value for key, value in release.items() if key != "download_ref"}
                for release in releases
            ],
        }

    async def grab_discovered(
        self, manga_id: str, provider: str, release_id: str
    ) -> dict[str, Any]:
        """Bind one release-first search result to a canonical series and grab it."""

        normalized_provider = str(provider or "").strip().casefold()
        if normalized_provider != "prowlarr":
            raise ValueError("Add New discovery currently supports Prowlarr releases")
        key = (DISCOVERY_SERIES_ID, normalized_provider, release_id)
        cached = self._release_cache.get(key)
        now = asyncio.get_running_loop().time()
        if cached is None or now - cached[0] > 900:
            raise ValueError("Search Add New again before selecting this release")
        # get_manga validates the canonical target before the opaque release is
        # made available to the normal grab path.
        self.database.get_manga(manga_id)
        self._release_cache[(manga_id, normalized_provider, release_id)] = cached
        return await self.grab(manga_id, normalized_provider, release_id)

    def _expire_release_cache(self, now: float) -> None:
        expired = [
            key for key, (seen, _) in self._release_cache.items() if now - seen > 900
        ]
        for key in expired:
            self._release_cache.pop(key, None)

    async def grab_known_release(
        self, manga_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Grab a release Tankarr already identified, refreshing its reference.

        An indexer's download reference is short-lived, so a release recorded
        minutes or months ago can no longer be grabbed by reference. The
        release itself has not changed: search again and use the live entry
        with the same info hash.
        """

        provider = str(payload.get("provider") or "prowlarr").casefold()
        release_id = str(payload.get("id") or "")
        info_hash = str(payload.get("info_hash") or "").casefold()
        title = str(payload.get("title") or "").strip()
        key = (manga_id, provider, release_id)
        issue = str(payload.get("issue") or "") or None
        loop = asyncio.get_running_loop()
        if payload.get("download") or payload.get("magnet_url"):
            self._release_cache[key] = (loop.time(), dict(payload))
            try:
                return await self.grab(*key, issue=issue)
            except ValueError:
                logger.info("Stored reference for %s expired; searching again", title)
        found = await self.search(manga_id, title or None, limit=50)
        releases = found.get("results") or []
        match = next(
            (
                item
                for item in releases
                if str(item.get("info_hash") or "").casefold() == info_hash
            ),
            None,
        ) or next(
            (item for item in releases if str(item.get("title") or "") == title),
            None,
        )
        if match is None:
            raise ValueError(
                "That release is no longer offered by any configured indexer"
            )
        return await self.grab(
            manga_id,
            str(match.get("provider") or provider),
            str(match["id"]),
            issue=issue,
        )

    def found_release(
        self, manga_id: str, provider: str, release_id: str, *, discovered: bool = False
    ) -> dict[str, Any] | None:
        """What a search found under this id, while a grab can still use it."""

        key = DISCOVERY_SERIES_ID if discovered else manga_id
        cached = self._release_cache.get(
            (key, str(provider or "").casefold(), release_id)
        )
        return cached[1] if cached else None

    def remember_decisions(self, manga_id: str, results: list[dict[str, Any]]) -> None:
        """Keep what the person is shown of each result for their grab of it."""

        for shown in results:
            found = self.found_release(manga_id, shown["provider"], shown["id"])
            if found is not None:
                found["decision"] = shown["decision"]

    async def grab_by_hand(
        self,
        manga_id: str,
        provider: str,
        release_id: str,
        *,
        chapter: str | None = None,
        volume: str | None = None,
    ) -> dict[str, Any]:
        """Grab what a person picked, for the chapter or book they searched.

        When the library has that one already, the release is there to replace
        it. A release that the import would refuse is refused here, before the
        download instead of after it.
        """

        asked = chapter is not None or volume is not None
        release = self.found_release(manga_id, provider, release_id) or {}
        issue = (release.get("decision") or {}).get("issue")
        if not asked and issue is not None:
            chapter = issue
        elif not asked:
            chapter, volume = release.get("chapter"), release.get("volume")
        replaces: Held | None = None
        if chapter is not None or volume is not None:
            owned, held = slot_owner(
                await asyncio.to_thread(self.database.list_all_chapters, manga_id),
                chapter=chapter,
                volume=volume,
            )
            if owned and not asked:
                raise ValueError(
                    "The library already has what this release contains. To replace "
                    "that file, open Interactive Search on the chapter or book itself"
                )
            if owned and held is None:
                raise ValueError(NOT_REPLACEABLE)
            replaces = held
        return await self.grab(
            manga_id,
            provider,
            release_id,
            replaces=replaces,
            issue=issue if issue == chapter else None,
        )

    async def grab(
        self,
        manga_id: str,
        provider: str,
        release_id: str,
        *,
        translation: dict | None = None,
        replaces: Held | None = None,
        issue: str | None = None,
    ) -> dict[str, Any]:
        """Hand a found release to its client.

        ``replaces`` is the owned file that the import may put in the recycle
        bin once the new one is ready; without it owned files are left alone.
        ``issue`` is the issue that a person confirmed a release numbered as a
        book to be ("Asterix v01").
        """

        # An automatic search that is about to take the same book has to see
        # this job, or finish first.
        async with (
            self.pending.series_lock(manga_id) if self.pending else nullcontext()
        ):
            job, release = self.reserve(
                manga_id,
                provider,
                release_id,
                translation=translation,
                replaces=replaces,
                issue=issue,
            )
        return job if release is None else await self.hand_over(job, release)

    def reserve(
        self,
        manga_id: str,
        provider: str,
        release_id: str,
        *,
        translation: dict | None = None,
        replaces: Held | None = None,
        volume: int | None = None,
        chapter: str | None = None,
        issue: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """The part of a grab before the first request: the job that takes the slot.

        From here on every search sees the book or chapter as on its way. The
        release still has to be handed over; it is ``None`` when its job is
        live already. ``volume`` and ``chapter`` say what the caller knows and
        the name of the release may not.
        """

        self.service.assert_mutations_allowed()
        if (memo := current_memo()) is not None:
            memo.forget_answers()
        manga = self.database.get_manga(manga_id)
        if translation is None and manga["preferred_language"] != "en":
            raise ValueError("The series translation language must be English")
        if translation is not None:
            from tankarr.translation_policy import processor_languages

            if (
                not self.settings.translation_enabled
                or translation.get("target_language") != manga["preferred_language"]
                or translation.get("source_language")
                not in processor_languages(manga, self.settings)
            ):
                raise ValueError(
                    "Translation fallback is disabled or its language profile changed"
                )
        normalized_provider = str(provider or "").casefold()
        if normalized_provider not in TORRENT_IMPORT_PROVIDERS:
            raise ValueError("Unsupported torrent release provider")
        cached = self._release_cache.get((manga_id, normalized_provider, release_id))
        now = asyncio.get_running_loop().time()
        if cached is None or now - cached[0] > 900:
            raise ValueError("Search releases again before selecting this result")
        release = dict(cached[1])
        if issue is not None:
            release |= {"volume": None, "chapter": issue}
        existing = self.database.get_torrent_download_by_hash(release["info_hash"])
        if existing is not None:
            if existing["manga_id"] != manga_id:
                raise ValueError("This torrent is already assigned to another series")
            existing_translation = (existing.get("language_evidence") or {}).get(
                "translation_request"
            )
            if existing_translation != translation:
                raise ValueError("This download already has a different import purpose")
            # A grab that failed is not an answer to a new one: the operator is
            # asking for this release again, with a reference that works now.
            # Anything still live is returned as it stands.
            if existing["status"] != "failed":
                return existing, None

        job = self.database.create_torrent_download(manga_id, release)
        if chapter is not None:
            job = self.database.update_torrent_download(job["id"], chapter_hint=chapter)
        elif volume is not None:
            job = self.database.update_torrent_download(
                job["id"], volume_hint=str(volume)
            )
        if translation is not None:
            job = self.database.update_torrent_download(
                job["id"], language_evidence={"translation_request": translation}
            )
        if replaces is not None:
            job = self.database.update_torrent_download(
                job["id"],
                replaces={replaces.chapter_id: replaces.content_sha256},
                volume_hint=str(replaces.volume) if replaces.volume else None,
                chapter_hint=replaces.chapter,
            )
        return job, release

    async def hand_over(
        self, job: dict[str, Any], release: dict[str, Any]
    ) -> dict[str, Any]:
        """Give a reserved release to its client; a failure frees the slot."""

        job_id = int(job["id"])
        self._handing_over.add(job_id)
        try:
            return await self._hand_over(job, release)
        finally:
            self._handing_over.discard(job_id)

    def _hand_over_moved_on(self, job: dict[str, Any]) -> bool:
        """Whether the client's "not here" is about a hand-over under way.

        One that ended after this pass read its jobs counts as well: what the
        client answered may be older than the release it has received since.
        """

        if int(job["id"]) in self._handing_over:
            return True
        try:
            now = self.database.get_torrent_download(job["id"])
        except KeyError:  # discarded meanwhile
            return True
        return any(
            now.get(key) != job.get(key)
            for key in ("status", "qbit_state", "client_id")
        )

    async def _hand_over(
        self, job: dict[str, Any], release: dict[str, Any]
    ) -> dict[str, Any]:
        if str(release.get("protocol") or "torrent") == DIRECT_PROTOCOL:
            self.database.set_torrent_download_protocol(job["id"], DIRECT_PROTOCOL)
            job = self.database.update_torrent_download(
                job["id"],
                status="queued",
                progress=0,
                message="Queued for direct download",
            )
            self._start_direct_download(job)
            return self.database.get_torrent_download(job["id"])
        if str(release.get("protocol") or "torrent") == "usenet":
            self.database.set_torrent_download_protocol(job["id"], "usenet")
            try:
                if self.sabnzbd is None or not self.sabnzbd.configured:
                    raise SABnzbdError(
                        "SABnzbd is not configured: set it under Settings → Indexers & downloads"
                    )
                nzo_id = await self.sabnzbd.add_nzb_url(
                    str(release.get("download_ref") or ""),
                    name=str(release.get("title") or "nzb"),
                )
                return self.database.update_torrent_download(
                    job["id"],
                    status="queued",
                    client_id=nzo_id,
                    message="Queued in SABnzbd",
                )
            except Exception as exc:
                self.database.update_torrent_download(
                    job["id"],
                    status="failed",
                    message=redact_secrets(failure_text(exc)),
                    failure_scope=""
                    if _handover_unknown(exc)
                    else _handover_scope(exc),
                )
                raise
        try:
            current = await self.qbittorrent.torrent_info(release["info_hash"])
            if (
                current is not None
                and str(current.get("category") or "")
                != self.settings.qbittorrent_category
            ):
                raise ForeignTorrentError(
                    "The same torrent already exists outside Tankarr's qBittorrent category"
                )
            if current is None:
                await self._add_release(release)
                current = await self.qbittorrent.wait_for_torrent(release["info_hash"])
            return self._record_qbit_state(job, current)
        except Exception as exc:
            self.database.update_torrent_download(
                job["id"],
                status="failed",
                message=redact_secrets(failure_text(exc)),
                failure_scope=_handover_scope(exc),
            )
            raise

    def _wait_for_folder(
        self, job: dict[str, Any], exc: LibraryRootUnavailable
    ) -> dict[str, Any]:
        """The download is fine and so are the other folders: it is tried again."""

        return self.database.update_torrent_download(
            job["id"],
            status="completed",
            message=f"Waiting for the library folder: {exc}",
            failure_scope=LOCAL,
        )

    def _imports_held(self) -> bool:
        return bool((self.service.local_fault() or {}).get("paused"))

    async def _notify_failed(self, polled: list[dict[str, Any]]) -> None:
        """Say which of the polled downloads failed in this pass.

        "On download failed" covers every download job, not only the ones a
        catalogue source fetches: a refused import, a SABnzbd failure or a
        stalled torrent is the same news for the operator.
        """

        notifier = getattr(self.service, "notifier", None)
        if notifier is None or not polled:
            return
        for before in polled:
            try:
                job = self.database.get_torrent_download(int(before["id"]))
            except KeyError:
                continue  # removed meanwhile
            if job.get("status") != "failed":
                continue
            try:
                title = self.database.get_manga(
                    str(job["manga_id"]), include_logical_counts=False
                )["title"]
            except KeyError:
                title = str(job.get("title") or "")
            detail = redact_secrets(
                f"{job.get('title') or ''}: {job.get('message') or 'Download failed'}"
            )[:500]
            await notifier.job_failed(title, detail)

    @staticmethod
    def _note_poll_error(job: dict[str, Any], exc: Exception) -> None:
        # Without a traceback: it could quote a URL with a key in it.
        logger.error(
            "Download %s could not be checked: %s",
            job["id"],
            redact_secrets(failure_text(exc))[:500],
        )

    async def poll_once(self) -> dict[str, int]:
        async with self._operation_lock:
            checked = 0
            imported = 0
            unreachable: httpx.HTTPError | None = None
            # The first error nothing below expects. The other jobs go on; the
            # pass still counts as failed, so the status page shows it.
            unexpected: Exception | None = None
            # A full disk or a missing library fails every import alike.
            auto_import = self.settings.torrent_auto_import and not self._imports_held()
            # Apply the current per-file rules to unfinished legacy decisions.
            # The recycle sweep retries every payload retirement that did not
            # finish, including refusals under the delete completed actions.
            if not getattr(self.settings, "restored_safe_mode", False):
                for failed in self.database.list_torrent_downloads(
                    statuses=("failed",), limit=500
                ):
                    if failed.get("qbit_state") == "recycle_pending":
                        try:
                            await self._recycle_rejected_payload(failed)
                        except Exception as exc:  # noqa: BLE001 - the next pass retries
                            unexpected = unexpected or exc
                            self._note_poll_error(failed, exc)
                for previous in self.database.list_torrent_downloads(
                    statuses=("review",), limit=500
                ):
                    self.database.update_torrent_download(
                        previous["id"],
                        status="completed",
                        message="Applying automatic per-file import checks",
                    )
            jobs = self.database.list_torrent_downloads(
                statuses=POLLABLE_STATUSES, limit=500
            )
            states = _TorrentStates(
                self.qbittorrent,
                [
                    job["info_hash"]
                    for job in jobs
                    if not self._is_direct(job)
                    and str(job.get("protocol") or "torrent") != "usenet"
                ],
            )
            for job in jobs:
                checked += 1
                try:
                    if self._is_direct(job):
                        updated = await self._poll_direct(job)
                        if (
                            updated is not None
                            and updated["status"] == "completed"
                            and auto_import
                        ):
                            result = await self._import(
                                updated, {}, confirm_language=False
                            )
                            imported += int(result["status"] == "imported")
                        continue
                    if str(job.get("protocol") or "torrent") == "usenet":
                        updated = await self._poll_usenet(job)
                        if (
                            updated is not None
                            and updated["status"] == "completed"
                            and auto_import
                            and self.sabnzbd is not None
                            and self.sabnzbd.import_ready
                        ):
                            result = await self._import(
                                updated,
                                updated.get("_state") or {},
                                confirm_language=False,
                            )
                            imported += int(result["status"] == "imported")
                        continue
                    if unreachable is not None:
                        continue  # do not wait out a timeout for every torrent
                    try:
                        current = await states.get(job["info_hash"])
                    except httpx.HTTPError as exc:
                        unreachable = exc
                        continue
                    if current is None:
                        # Deleted by hand in qBittorrent: the job fails and is not
                        # re-grabbed automatically; Retry re-adds the same release.
                        if self._hand_over_moved_on(job):
                            continue
                        if not job.get("qbit_state"):
                            self.database.update_torrent_download(
                                job["id"],
                                status="failed",
                                message="Interrupted before qBittorrent received it",
                                failure_scope=LOCAL,
                            )
                            continue
                        self.database.update_torrent_download(
                            job["id"],
                            status="failed",
                            qbit_state="removed",
                            message=REMOVED_EXTERNALLY,
                        )
                        continue
                    updated = self._record_qbit_state(job, current)
                    if updated["status"] == "queued" and self._metadata_timed_out(
                        job, current
                    ):
                        await self._abandon_metadata_stall(job)
                        continue
                    if updated["status"] in {
                        "queued",
                        "downloading",
                    } and self._stalled_out(job, current):
                        await self._abandon(
                            job,
                            "No progress for "
                            f"{self.settings.torrent_stalled_timeout_minutes} minutes",
                            "stalled_timeout",
                        )
                        continue
                    if (
                        updated["status"] == "completed"
                        and auto_import
                        and self.qbittorrent.import_ready
                    ):
                        result = await self._import(
                            updated, current, confirm_language=False
                        )
                        imported += int(result["status"] == "imported")
                except (QBitTorrentError, SABnzbdError) as exc:
                    # One client's ownership/error state must not starve other jobs.
                    # Category guards durably fail only the affected download.
                    self.database.update_torrent_download(
                        job["id"], message=redact_secrets(str(exc))[:500]
                    )
                except Exception as exc:  # noqa: BLE001 - one job must not stop the pass
                    unexpected = unexpected or exc
                    self._note_poll_error(job, exc)
            await self._notify_failed(jobs)
            if unreachable is not None:
                # Usenet and direct jobs were served; the outage still counts
                # as a failed poll, so the status page shows it.
                raise unreachable
            seeded = await self._finish_seeded()
            if unexpected is not None:
                raise unexpected
            self.last_poll_at = datetime.now(UTC).isoformat()
            result = {"checked": checked, "imported": imported}
            if seeded:
                result["removed_after_seeding"] = seeded
            return result

    # -- direct downloads (archive.org) ----------------------------------

    def _start_direct_download(self, job: dict[str, Any]) -> None:
        if self._stopping:
            return
        job_id = int(job["id"])
        current = self._direct_tasks.get(job_id)
        if current is not None and not current.done():
            return
        self._direct_tasks[job_id] = asyncio.create_task(
            self._direct_download(job), name=f"tankarr-direct-{job_id}"
        )

    def _direct_destination(self, job: dict[str, Any]) -> Path:
        url = str(job.get("torrent_url") or "")
        name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        # Decode before checking the basename: an encoded slash must never
        # turn an archive.org filename into an absolute/local filesystem path.
        if any(character in name for character in ("/", "\\", "\0")):
            raise ValueError("Direct download has an unsafe filename")
        job_id = int(job["id"])
        if job_id <= 0:
            raise ValueError("Direct download has an invalid job id")
        if not name or name.startswith("."):
            name = f"{job_id}.cbz"
        root = self.direct_download_dir.resolve()
        directory = root / str(job_id)
        if directory.is_symlink() or (directory / name).is_symlink():
            raise ValueError("Direct download destination must not be a symlink")
        return directory / name

    async def _direct_download(self, job: dict[str, Any]) -> None:
        job_id = int(job["id"])
        client = self.internet_archive
        try:
            if client is None:
                raise RuntimeError("Internet Archive is not configured")
            destination = self._direct_destination(job)
            self.database.update_torrent_download(
                job_id, status="downloading", message="Downloading from archive.org"
            )

            async def report(written: int, total: int) -> None:
                progress = (written / total) if total else 0.0
                self.database.update_torrent_download(
                    job_id,
                    status="downloading",
                    progress=max(0.0, min(progress, 0.999)),
                    message=f"Downloading from archive.org · {written // (1024 * 1024)} MiB",
                )

            path = await client.download(
                str(job["torrent_url"]),
                destination,
                expected_size=int(job.get("size_bytes") or 0),
                progress=report,
            )
            self.database.update_torrent_download(
                job_id,
                status="completed",
                progress=1,
                content_path=path,
                message="Downloaded from archive.org",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the job records its failure
            scope = self._transfer_scope(exc)
            if scope == LOCAL:
                advice = "Solve this on the host, then press Retry"
            elif scope == SERVICE:
                advice = (
                    "archive.org may be busy: press Retry later, and the download "
                    "continues where it stopped"
                )
            else:
                advice = "Press Retry, or choose another release if it fails again"
            reason = redact_secrets(failure_text(exc)).rstrip(". ")[:350]
            self.database.update_torrent_download(
                job_id,
                status="failed",
                message=f"{reason}. {advice}.",
                failure_scope=scope,
            )

    def _transfer_scope(self, exc: Exception) -> str:
        """``local`` or ``service`` when another try may work, else empty."""

        if pauses_downloads(exc):
            self.service.note_local_fault(exc)
        scope = SERVICE if source_outage(str(exc)) else failure_scope(exc)
        return scope if scope in {LOCAL, SERVICE} else ""

    async def _poll_direct(self, job: dict[str, Any]) -> dict[str, Any] | None:
        """Keep a direct job moving: restart what a restart interrupted."""

        job_id = int(job["id"])
        status = str(job.get("status") or "")
        task = self._direct_tasks.get(job_id)
        if status in {"adding", "queued", "downloading", "checking"}:
            if task is None or task.done():
                if not self.direct_available:
                    return self.database.update_torrent_download(
                        job_id,
                        status="failed",
                        message="Internet Archive is disabled in Settings",
                        failure_scope=LOCAL,
                    )
                self._start_direct_download(self.database.get_torrent_download(job_id))
            return None
        if status == "completed":
            content = job.get("content_path")
            if not content or not Path(str(content)).exists():
                return self.database.update_torrent_download(
                    job_id,
                    status="failed",
                    message="The downloaded file is gone; Retry fetches it again",
                    failure_scope=LOCAL,
                )
            return job
        return None

    def _discard_direct_files(self, job: dict[str, Any]) -> None:
        task = self._direct_tasks.pop(int(job["id"]), None)
        if task is not None and not task.done():
            task.cancel()
        try:
            folder = (self.direct_download_dir / str(job["id"])).resolve()
            root = self.direct_download_dir.resolve()
            if folder != root and folder.is_relative_to(root) and folder.exists():
                shutil.rmtree(folder, ignore_errors=True)
        except (RuntimeError, OSError):
            pass

    async def _poll_usenet(self, job: dict[str, Any]) -> dict[str, Any] | None:
        if self._hand_over_moved_on(job):
            return None
        if self.sabnzbd is None or not self.sabnzbd.configured:
            return self.database.update_torrent_download(
                job["id"],
                status="failed",
                message="SABnzbd is not configured",
                failure_scope=LOCAL,
            )
        nzo_id = str(job.get("client_id") or "")
        if not nzo_id:
            return self.database.update_torrent_download(
                job["id"],
                status="failed",
                message="Interrupted before SABnzbd received it",
                failure_scope=LOCAL,
            )
        state = await self.sabnzbd.job_state(nzo_id)
        if state is None:
            return self.database.update_torrent_download(
                job["id"],
                status="failed",
                qbit_state="removed",
                message=REMOVED_EXTERNALLY.replace("qBittorrent", "SABnzbd"),
            )
        return self._record_sab_state(job, state)

    def _assert_managed_category(self, job, state, *, usenet=False):
        category = (
            self.settings.sabnzbd_category
            if usenet
            else self.settings.qbittorrent_category
        )
        actual = (
            state.get("cat") or state.get("category")
            if usenet
            else state.get("category")
        )
        if str(actual or "") == category:
            return
        client = "SABnzbd" if usenet else "qBittorrent"
        message = f"Download moved outside Tankarr's {client} category; restore the category before retrying"
        self.database.update_torrent_download(
            job["id"],
            status="failed" if job["status"] in POLLABLE_STATUSES else None,
            qbit_state="outside_category",
            message=message,
        )
        error = SABnzbdError if usenet else QBitTorrentError
        raise error(message)

    def _record_sab_state(
        self, job: dict[str, Any], state: dict[str, Any]
    ) -> dict[str, Any]:
        self._assert_managed_category(job, state, usenet=True)
        raw_status = str(state.get("status") or "").strip()
        normalized = raw_status.casefold()
        local = False
        if state.get("where") == "queue":
            try:
                progress = max(
                    0.0, min(1.0, float(str(state.get("percentage") or "0")) / 100.0)
                )
            except ValueError:
                progress = 0.0
            if normalized in {"downloading", "fetching"} or progress > 0:
                status, message = (
                    "downloading",
                    f"Downloading from Usenet ({progress * 100:.1f}%)",
                )
            elif normalized in {"paused"}:
                status, message = "queued", "Paused in SABnzbd"
            else:
                status, message = "queued", "Queued in SABnzbd"
        elif normalized == "completed":
            status, progress, message = (
                "completed",
                1.0,
                "Download complete; ready to import",
            )
        elif normalized == "failed":
            status, progress, message = (
                "failed",
                1.0,
                redact_secrets(
                    f"SABnzbd: {state.get('fail_message') or 'download failed'}"
                )[:300],
            )
            local = sabnzbd_local_fault(message)
            if job.get("status") != "failed" and not local:
                # Missing articles or a failed unpack stay missing when the
                # same NZB is fetched again, from this indexer or another.
                self.database.block_failed_release(job, message)
        else:
            status, progress, message = (
                "checking",
                1.0,
                f"SABnzbd is post-processing ({raw_status or 'working'})",
            )
        updated = self.database.update_torrent_download(
            job["id"],
            status=status,
            progress=progress,
            qbit_state=raw_status[:100] or None,
            message=message,
            failure_scope=LOCAL if local else "",
        )
        updated["_state"] = state
        return updated

    def _record_qbit_state(
        self, job: dict[str, Any], current: dict[str, Any]
    ) -> dict[str, Any]:
        self._assert_managed_category(job, current)
        qbit_state = str(current.get("state") or "unknown")
        normalized = qbit_state.casefold()
        progress = max(0.0, min(1.0, float(current.get("progress") or 0)))
        if normalized in FAILED_QBIT_STATES:
            status = "failed"
            message = f"qBittorrent state: {qbit_state}"
        elif progress >= 1 or normalized in COMPLETE_QBIT_STATES:
            status = "completed"
            progress = 1.0
            message = "Download complete; ready to import"
        elif normalized in CHECKING_QBIT_STATES:
            status = "checking"
            message = "qBittorrent is checking the download"
        elif progress > 0:
            status = "downloading"
            source = str(job.get("indexer") or job.get("source") or "torrent")
            message = f"Downloading from {source} peers ({progress * 100:.1f}%)"
        else:
            status = "queued"
            message = "Queued in qBittorrent"
        return self.database.update_torrent_download(
            job["id"],
            status=status,
            progress=progress,
            qbit_state=qbit_state,
            message=message,
            # qBittorrent stops with these states when its storage fails.
            failure_scope=LOCAL,
        )

    async def _completed_content(self, job: dict[str, Any]) -> Path:
        """Where the client stored a finished download that no import has read.

        The path is saved on the job only when an import starts, so with
        automatic import off it has to come from the client.
        """

        if job["status"] not in {"completed", "review"} or self._is_direct(job):
            raise FileNotFoundError("This release has no completed content yet")
        if str(job.get("protocol") or "torrent") == "usenet":
            client, name = self.sabnzbd, "SABnzbd"
            if client is None:
                raise FileNotFoundError("SABnzbd is not configured")
            nzo_id = str(job.get("client_id") or "")
            current = await client.job_state(nzo_id) if nzo_id else None
        else:
            client, name = self.qbittorrent, "qBittorrent"
            current = await client.torrent_info(job["info_hash"])
        if current is None:
            raise FileNotFoundError(f"This download is missing from {name}")
        return client.local_content_path(current)

    async def contents(self, download_id: int) -> dict[str, Any]:
        """What the completed release actually holds, so a human can choose.

        Each file carries the volume/chapter Tankarr derived from its name and
        whether that slot is contested (two editions of one volume) or already
        in the library, which is exactly the evidence the choice needs.
        """

        job = self.database.get_torrent_download(download_id)
        content = job.get("content_path") or await self._completed_content(job)
        scan = await asyncio.to_thread(
            self.importer.scan_torrent_content,
            Path(content),
            release_title=str(job.get("title") or ""),
            manga_id=str(job["manga_id"]),
        )
        language = str(job["language"])
        owned = {
            local_release_identity(
                language, chapter.get("volume"), chapter.get("chapter")
            )
            for chapter in self.database.list_all_chapters(str(job["manga_id"]))
            if chapter.get("downloaded")
        }
        slots: dict[str, int] = {}
        for item in scan["items"]:
            if item.get("volume") or item.get("chapter"):
                identity = local_release_identity(
                    language, item.get("volume"), item.get("chapter")
                )
                slots[identity] = slots.get(identity, 0) + 1
        files = []
        for item in scan["items"]:
            numbered = bool(item.get("volume") or item.get("chapter"))
            identity = (
                local_release_identity(
                    language, item.get("volume"), item.get("chapter")
                )
                if numbered
                else None
            )
            files.append(
                {
                    "path": str(item["path"]),
                    "size": int(item.get("size") or 0),
                    "pages": int(item.get("images") or 0),
                    "volume": item.get("volume"),
                    "chapter": item.get("chapter"),
                    "numbered": numbered,
                    "contested": bool(identity and slots.get(identity, 0) > 1),
                    "already_owned": bool(identity and identity in owned),
                }
            )
        files.sort(key=lambda entry: entry["path"])
        return {
            "id": job["id"],
            "manga_id": job["manga_id"],
            "title": job["title"],
            "files": files,
            "skipped": [dict(entry) for entry in scan.get("skipped") or []],
        }

    async def import_now(
        self,
        download_id: int,
        *,
        confirm_language: bool = False,
        skip_unnumbered: bool = False,
        selected_paths: set[str] | None = None,
        assigned: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.service.assert_mutations_allowed()
        async with self._operation_lock:
            job = self.database.get_torrent_download(download_id)
            if job["status"] not in {"completed", "review", "failed"}:
                raise ValueError("Only completed or review downloads can be imported")
            if self._is_direct(job):
                content = Path(str(job.get("content_path") or ""))
                if not str(job.get("content_path") or "") or not content.exists():
                    raise FileNotFoundError(
                        "The downloaded file is gone; Retry fetches it again"
                    )
                return await self._import(
                    job,
                    {},
                    confirm_language=confirm_language,
                    skip_unnumbered=skip_unnumbered,
                    selected_paths=selected_paths,
                    assigned=assigned,
                )
            if str(job.get("protocol") or "torrent") == "usenet":
                current_job = await self._poll_usenet(job)
                if current_job is None or current_job["status"] != "completed":
                    raise ValueError("SABnzbd has not completed this download")
                return await self._import(
                    current_job,
                    current_job.get("_state") or {},
                    confirm_language=confirm_language,
                    skip_unnumbered=skip_unnumbered,
                    selected_paths=selected_paths,
                    assigned=assigned,
                )
            current = await self.qbittorrent.torrent_info(job["info_hash"])
            if current is None:
                raise FileNotFoundError("Torrent is missing from qBittorrent")
            current_job = self._record_qbit_state(job, current)
            if current_job["status"] != "completed":
                raise ValueError("qBittorrent has not completed this download")
            return await self._import(
                current_job,
                current,
                confirm_language=confirm_language,
                skip_unnumbered=skip_unnumbered,
                selected_paths=selected_paths,
                assigned=assigned,
            )

    def _edition_conflict(self, job: dict[str, Any]) -> str | None:
        """Refuse loose chapters when an explicitly book-based collection owns books.

        Whole books are always assessed per slot by the importer, including when
        the existing coverage consists only of chapter files.
        """

        try:
            manga = self.database.get_manga(str(job.get("manga_id") or ""))
        except KeyError:
            return None
        language = str(job.get("language") or manga.get("preferred_language") or "en")
        owned = [
            chapter
            for chapter in self.database.list_chapters(str(manga["id"]), language)
            if chapter.get("downloaded")
        ]
        if not owned:
            return None
        books = sum(1 for chapter in owned if is_volume_release(chapter))
        parts = len(owned) - books
        unit = normalize_series_unit(manga.get("series_unit_override"))
        if unit is None:
            if books and not parts:
                unit = "volumes"
            elif parts and not books:
                unit = "chapters"
            else:
                return None
        if str(job.get("volume_hint") or "").strip():
            kind = "volume"
        else:
            kind = classify_release(
                title=str(job.get("title") or ""),
                size_bytes=int(job.get("size_bytes") or 0) or None,
                language=language,
            ).kind
        title = str(manga.get("title") or job.get("manga_id"))
        # Whole books can fill their slots even when chapters already cover them.
        if unit == "volumes" and kind == "chapter" and books:
            return (
                f"Edition mismatch: {title} is kept as books ({books} on disk) "
                "and this release is a chapter, so importing it would add a "
                "second edition of the same pages. The automatic import was refused."
            )
        return None

    async def _import(
        self,
        job: dict[str, Any],
        current: dict[str, Any],
        *,
        confirm_language: bool,
        skip_unnumbered: bool = False,
        selected_paths: set[str] | None = None,
        assigned: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if self._is_direct(job):
            content = Path(str(job.get("content_path") or ""))
            if not str(job.get("content_path") or "") or not content.exists():
                return self.database.update_torrent_download(
                    job["id"],
                    status="failed",
                    message="The downloaded file is gone; Retry fetches it again",
                    failure_scope=LOCAL,
                )
        elif str(job.get("protocol") or "torrent") == "usenet":
            content = self.sabnzbd.local_content_path(current)
        else:
            content = self.qbittorrent.local_content_path(current)
        if (job.get("language_evidence") or {}).get("translation_request"):
            translations = getattr(self, "translations", None)
            if translations is None:
                return self.database.update_torrent_download(
                    job["id"],
                    status="completed",
                    message="Waiting for translation fallback",
                )
            return await translations.stage_torrent(job, content)
        # Persist the operator's complete plan before any import I/O. A
        # resumed import must keep both the chosen files and their numbering.
        job = self.database.update_torrent_download(
            job["id"],
            status="importing",
            content_path=content,
            message="Normalizing archive and auditing English with OCR",
            selected_paths=sorted(selected_paths)
            if selected_paths is not None
            else None,
            assigned=assigned,
            # This attempt answers the question, or asks it again.
            language_evidence={
                key: value
                for key, value in (job.get("language_evidence") or {}).items()
                if key != LANGUAGE_QUESTION
            },
        )
        # An automatic retry (a restart mid-import, the poller picking the job
        # back up) carries no selection of its own: fall back to the one the
        # operator already made rather than taking the whole release.
        if selected_paths is None and job.get("selected_paths") is not None:
            selected_paths = set(job["selected_paths"])
        if assigned is None:
            assigned = job.get("assigned")
        try:
            folder = LibraryRoots(self.settings, self.database).of_series(
                str(job["manga_id"])
            )
            if folder is not None:
                self.service._additional_root(folder)
                self.service.assert_folder_not_full(folder)
        except LibraryRootUnavailable as exc:
            return self._wait_for_folder(job, exc)
        if selected_paths is None and assigned is None:
            conflict = self._edition_conflict(job)
            if conflict:
                return await self._refuse_import(job, content, conflict)
        try:
            result = await self.importer.import_torrent_download(
                job,
                content,
                confirm_language=confirm_language,
                skip_unnumbered=skip_unnumbered or not confirm_language,
                selected_paths=selected_paths,
                assigned=assigned,
                automatic_decision=not confirm_language,
            )
        except LanguageReviewRequired as exc:
            # Weak OCR is not a contradiction: say which one stopped the import.
            refused = any(
                (audit.get("automatic_decision") or audit).get("verdict") == "refused"
                for audit in exc.evidence.get("ocr") or []
            )
            if not refused:
                return self._hold_for_language(
                    job,
                    content,
                    "Not imported yet: OCR could not confirm the pages are English. "
                    "Confirm the language to import them, or remove the download "
                    "to search for another release.",
                    exc.evidence,
                )
            return await self._refuse_import(
                job,
                content,
                "Import refused: the pages or release language conflict with the series language.",
                evidence=exc.evidence,
            )
        except TorrentImportAmbiguous as exc:
            reasons = {item.get("reason") for item in exc.skip_decisions}
            return await self._refuse_import(
                job,
                content,
                "Import refused: the library already has everything in this release. "
                "To replace a file, open Interactive Search on its chapter or book."
                if reasons == {"already_owned"}
                else "Import refused: no unambiguous numbered books remain after automatic selection."
                if exc.skip_decisions
                else f"Import refused: {exc}",
                evidence={
                    "import_decisions": {
                        "imported_paths": [],
                        "already_owned_paths": [],
                        "skipped": getattr(exc, "skip_decisions", []),
                    }
                },
            )
        except ExternalImportConflict as exc:
            return await self._refuse_import(
                job, content, f"No useful books could be imported: {exc}"
            )
        except Exception as raised:
            exc = self.service.blame_full_folder(raised, str(job["manga_id"]))
            if isinstance(exc, LibraryRootUnavailable):
                return self._wait_for_folder(job, exc)
            held = pauses_downloads(exc)
            scope = self._transfer_scope(exc)
            if not held and not scope:
                self.database.block_failed_release(job, failure_text(exc))
            self.database.update_torrent_download(
                job["id"],
                # The download itself is fine: import it once this host is.
                status="completed" if held else "failed",
                message=redact_secrets(
                    f"{'Waiting for this host: ' if held else ''}{failure_text(exc)}"
                ),
                failure_scope=scope,
            )
            raise
        self.service.clear_local_fault()
        imported_books = int(result["books"])
        already_owned = int(result.get("already_owned") or 0)
        if imported_books:
            import_message = (
                f"Imported {imported_books} book(s) into the Comics library"
            )
            if already_owned:
                import_message += f"; skipped {already_owned} already in the library"
        else:
            import_message = (
                f"No new books imported; {already_owned} already in the library"
            )
        owned_paths = set(result.get("already_owned_paths") or [])
        extra_decisions = [
            decision
            for decision in result.get("skip_decisions", [])
            if decision.get("path") not in owned_paths
        ]
        unnumbered = sum(
            decision.get("reason") == "unnumbered" for decision in extra_decisions
        )
        if unnumbered:
            import_message += (
                f"; {unnumbered} file(s) need a volume or chapter number and "
                "were not imported"
            )
        if len(extra_decisions) > unnumbered:
            import_message += (
                f"; skipped {len(extra_decisions) - unnumbered} other file(s)"
            )
        evidence = dict(result["language_evidence"])
        evidence["import_decisions"] = {
            "imported_paths": result["paths"],
            "already_owned_paths": result.get("already_owned_paths", []),
            "skipped": extra_decisions,
        }
        if not imported_books:
            return await self._refuse_import(
                job, content, import_message, evidence=evidence
            )
        # An earlier refusal does not hold for a release that came in after all.
        self.database.unblock_failed_release(str(job["info_hash"]))
        if missed := self._slot_not_filled(job):
            import_message += f"; it does not hold {missed}"
            self.database.block_failed_release(job, f"Does not hold {missed}")
        updated = self.database.update_torrent_download(
            job["id"],
            status="imported",
            progress=1,
            content_path=content,
            imported_paths=result["paths"],
            language_evidence=evidence,
            message=import_message,
        )
        usenet = str(job.get("protocol") or "torrent") == "usenet"
        if extra_decisions:
            # The payload is the only copy of what was not imported.
            pass
        elif self._is_direct(job):
            # The staging copy has done its job; the library holds the book.
            self._discard_direct_files(job)
            updated = self.database.update_torrent_download(
                job["id"], qbit_state="removed"
            )
        elif self.completed_action == "remove_after_import" or (
            usenet and self.completed_action != "seed"
        ):
            try:
                updated = await self._remove_from_client(
                    updated,
                    "removed from SABnzbd" if usenet else "removed from qBittorrent",
                )
            except Exception as exc:  # noqa: BLE001 - the library import already succeeded
                self.database.update_torrent_download(
                    job["id"],
                    message=f"{updated.get('message')} · could not remove from qBittorrent: {exc}"[
                        :300
                    ],
                )
        try:
            await self.service.rerank_queued_jobs(str(job["manga_id"]))
        except Exception as exc:  # noqa: BLE001 - the books are already imported
            logger.warning(
                "Could not reconcile queued jobs after importing %s: %s",
                job["manga_id"],
                exc,
            )
        self._after_import(str(job["manga_id"]))
        return updated

    def _slot_not_filled(self, job: dict[str, Any]) -> str | None:
        """The one chapter or book a release was grabbed for and did not bring.

        That slot is still Wanted, and the same release would be found for it
        again: a name can promise another number than its files hold.
        """

        manga_id = str(job["manga_id"])
        chapter, volume = (
            canonical_number(hint) if decimal_number(hint) is not None else None
            for hint in (job.get("chapter_hint"), job.get("volume_hint"))
        )
        if chapter is None and volume is None:
            return None  # a pack, or a name without a number
        owned = [
            row
            for row in self.database.list_all_chapters(manga_id)
            if row["downloaded"]
        ]
        if chapter is not None:
            if any(
                canonical_number(row.get(key)) == chapter
                for row in owned
                for key in ("chapter", "canonical_chapter", "source_chapter")
            ):
                return None
            manga = self.database.get_manga(manga_id)
            metadata = (self.database.get_series_metadata(manga_id) or {}).get("data")
            return slot_label(manga, chapter, metadata or {}).lower()
        if any(
            is_volume_release(row) and canonical_number(row["volume"]) == volume
            for row in owned
        ):
            return None
        return f"volume {volume}"

    def _after_import(self, manga_id: str) -> None:
        """Complete the series from the catalogues, then tell the reader."""

        if self.settings.metadata_enabled:
            if manga_id in self._enriching:
                # That one may have looked at the files before this import.
                self._enrich_again.add(manga_id)
            else:
                self._enriching[manga_id] = asyncio.create_task(
                    self._enrich(manga_id), name=f"tankarr-enrich-{manga_id}"
                )
        self._tell_reader()

    async def _enrich(self, manga_id: str) -> None:
        try:
            while True:
                self._enrich_again.discard(manga_id)
                try:
                    await self.metadata.enrich_series(manga_id, force=False)
                except Exception:  # noqa: BLE001 - the metadata monitor retries later
                    logger.debug("Metadata of %s not complete", manga_id, exc_info=True)
                if manga_id not in self._enrich_again:
                    break
        finally:
            self._enriching.pop(manga_id, None)
        # Files may have changed after the reader was told of them.
        self._tell_reader()

    def _tell_reader(self) -> None:
        self._reader_due = True
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(
                self._refresh_reader(), name="tankarr-import-reader-refresh"
            )

    async def _refresh_reader(self) -> None:
        """Ask for one scan once no download is left to import."""

        while self._reader_due:
            if self._enriching:
                await asyncio.wait(
                    list(self._enriching.values()), timeout=READER_WAIT_SECONDS
                )
            self._reader_due = False
            if self.database.list_torrent_downloads(
                statuses=POLLABLE_STATUSES, limit=1
            ):
                continue
            refresh = getattr(self.service, "refresh_komga_library", None)
            if refresh is not None:
                try:
                    await refresh(reason="torrent_queue_drained")
                except Exception:  # noqa: BLE001 - maintenance retries it
                    logger.debug("Reader not refreshed after an import", exc_info=True)

    def release_blocklist(self) -> list[dict[str, Any]]:
        return self.database.list_release_blocklist(limit=5000)

    def clear_release_blocklist(self) -> int:
        self.service.assert_mutations_allowed()
        return self.database.clear_release_blocklist()

    def unblock_release(self, info_hash: str) -> None:
        self.service.assert_mutations_allowed()
        if not self.database.unblock_failed_release(info_hash):
            raise KeyError(info_hash)

    async def retry(self, download_id: int) -> dict[str, Any]:
        self.service.assert_mutations_allowed()
        async with self._operation_lock:
            job = self.database.get_torrent_download(download_id)
            if job["status"] not in {"failed", "review"}:
                raise ValueError("Only failed or review downloads can be retried")
            if self._is_direct(job):
                if not self.direct_available:
                    raise ValueError("Internet Archive is disabled in Settings")
                self.database.retry_torrent_download(download_id)
                self._start_direct_download(
                    self.database.get_torrent_download(download_id)
                )
                return self.database.get_torrent_download(download_id)
            if str(job.get("protocol") or "torrent") == "usenet":
                if self.sabnzbd is None or not self.sabnzbd.configured:
                    raise SABnzbdError("SABnzbd is not configured")
                state = await self.sabnzbd.job_state(str(job.get("client_id") or ""))
                if state is not None:
                    self._assert_managed_category(job, state, usenet=True)
                if state is None or (
                    state.get("where") == "history"
                    and str(state.get("status") or "").casefold() == "failed"
                ):
                    nzo_id = await self.sabnzbd.add_nzb_url(
                        str(job["torrent_url"]), name=str(job["title"])
                    )
                    self.database.update_torrent_download(job["id"], client_id=nzo_id)
                    job = self.database.get_torrent_download(download_id)
                    # SAB may not expose the new queue entry immediately. Do not
                    # read the previous failed history entry back into this retry.
                    state = {
                        "where": "queue",
                        "status": "Queued",
                        "cat": self.settings.sabnzbd_category,
                    }
                self.database.retry_torrent_download(download_id)
                return self._record_sab_state(
                    job, state or {"where": "queue", "status": "Queued"}
                )
            current = await self.qbittorrent.torrent_info(job["info_hash"])
            if current is None:
                await self._add_release(
                    {
                        "provider": job["source"],
                        "id": job["source_id"],
                        "info_hash": job["info_hash"],
                        "download_ref": job["torrent_url"],
                    }
                )
                current = await self.qbittorrent.wait_for_torrent(job["info_hash"])
            self.database.retry_torrent_download(download_id)
            return self._record_qbit_state(job, current)

    async def discard(
        self, download_id: int, *, delete_files: bool = True
    ) -> dict[str, Any]:
        async with self._operation_lock:
            job = self.database.get_torrent_download(download_id)
            if self._is_direct(job):
                if delete_files:
                    self._discard_direct_files(job)
                else:
                    task = self._direct_tasks.pop(int(job["id"]), None)
                    if task is not None and not task.done():
                        task.cancel()
            elif str(job.get("protocol") or "torrent") == "usenet":
                if self.sabnzbd is not None and job.get("client_id"):
                    await self.sabnzbd.delete(
                        str(job["client_id"]), delete_files=delete_files
                    )
            else:
                await self.qbittorrent.delete_torrent(
                    job["info_hash"], delete_files=delete_files
                )
            if (job.get("language_evidence") or {}).get(LANGUAGE_QUESTION):
                # Removing it is the answer: do not fetch the same pages again.
                self.database.block_failed_release(
                    job, "Removed while its language was in doubt"
                )
            self.database.delete_torrent_download(download_id)
            return {
                "id": download_id,
                "discarded": True,
                "torrent_files_deleted": delete_files,
            }

    async def _add_release(self, release: dict[str, Any]) -> None:
        provider = str(release.get("provider") or "").casefold()
        release_id = str(release["id"])
        info_hash = str(release["info_hash"])
        if provider == "prowlarr":
            kind, payload = await self.prowlarr.resolve_download(
                str(release.get("download_ref") or ""), info_hash
            )
            if kind == "magnet":
                await self.qbittorrent.add_magnet(
                    str(payload),
                    release_id=release_id,
                    expected_hash=info_hash,
                )
            else:
                if not isinstance(payload, bytes):
                    raise ValueError("Prowlarr returned an invalid torrent payload")
                await self.qbittorrent.add_torrent(
                    payload,
                    release_id=release_id,
                    expected_hash=info_hash,
                )
            return
        if provider == ADOPTED_PROVIDER:
            raise ValueError(
                "This torrent was added to qBittorrent by hand: add it again in "
                "Tankarr's category, then retry"
            )
        raise ValueError("Unsupported torrent release provider")
