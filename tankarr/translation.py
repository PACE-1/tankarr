"""Optional translation fallback, with local OCR or an external processor."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
import zipfile
from collections import Counter
from contextlib import suppress
from pathlib import Path

import httpx

from tankarr.archive import package_cbz_validated, sha256, validate_cbz
from tankarr.http import async_client
from tankarr.importer import LibraryImporter
from tankarr.local_translation import LocalTranslationError, translate_archive
from tankarr.providers.base import ProviderRequestError, ProviderUnavailableError
from tankarr.service import RecoveryBlocked, local_page_content_sha256
from tankarr.translation_policy import (
    eligible_source,
    matches_slot,
    processor_languages,
    slot_key,
    source_languages_to_search,
    source_rank,
    validate_translation_url,
)
from tankarr.translation_store import TranslationStore
from tankarr.translation_worker import (
    WorkerInterrupted,
    WorkerReviewRequired,
    WorkerUnavailable,
    run_worker,
    worker_executable,
)

logger = logging.getLogger(__name__)

# Retries wait one minute, then twice as long each time, up to an hour. A worker
# is asked more often: it may only have been busy.
RETRY_DELAY = 60
MAX_RETRY_DELAY = 3600
MAX_WORKER_RETRY_DELAY = 600
# An outage never fails a job, however long it lasts. The other failures do:
# "call", a request the endpoint accepted and did not answer (about 19 hours of
# retries); "run", a whole run that may repeat paid calls; "error", a bug.
FAILURE_LIMITS = {"call": 24, "run": 5, "error": 5}
OUTAGE_STATUSES = {408, 429, 502, 503, 504}
MAX_RECEIPT_BYTES = 4 * 1024**2


def processor_failure(result: dict) -> dict:
    failure = result.get("failure")
    return failure if isinstance(failure, dict) else {}


def failure_code(output: Path) -> str | None:
    """The category a runner recorded beside its missing result, when it did."""
    try:
        failure = json.loads(output.with_suffix(".failure.json").read_text())
        return failure.get("code")
    except (OSError, ValueError, AttributeError):
        return None


async def file_chunks(path: Path):
    with path.open("rb") as handle:
        while chunk := await asyncio.to_thread(handle.read, 1024 * 1024):
            yield chunk


class TranslationManager:
    def __init__(self, settings, database, service, release_sources):
        self.settings = settings
        self.database = database
        self.service = service
        self.release_sources = release_sources
        self.store = TranslationStore(database)
        self.importer = LibraryImporter(settings, database, service)
        self.task = None
        self.acquisition = None
        self._retry_after: dict[tuple[str, int], float] = {}
        self._failures: dict[tuple[str, int], Counter[str]] = {}
        self._resubmit: set[tuple[str, int]] = set()
        self.lock = asyncio.Lock()

    def directory(self, job: dict) -> Path:
        return self.settings.staging_dir / "translations" / job["id"]

    def attempt_directory(self, job: dict) -> Path:
        path = self.directory(job) / f"attempt-{job['attempts']}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _update_attempt(self, job: dict, **changes):
        return self.store.update(
            job["id"], expected_attempt=job["attempts"], active_only=True, **changes
        )

    def configured(self) -> bool:
        return bool(
            self.settings.translation_enabled
            and all(
                (
                    self.settings.translation_ai_url,
                    self.settings.translation_ai_model,
                    self.settings.translation_ai_api_key,
                )
            )
        )

    def enabled(self, manga: dict) -> bool:
        # Existing and newly added series follow the same global setting.
        return self.configured()

    async def queue_missing(self, manga_id: str) -> int:
        manga = self.database.get_manga(manga_id)
        if not self.enabled(manga):
            return 0
        self.service.assert_mutations_allowed()
        languages = processor_languages(manga, self.settings)
        if not languages or not self._missing(manga_id):
            return 0
        # Reuse any known foreign edition immediately, regardless of which
        # source language produced it or a legacy manual language list.
        queued = await self._queue_sources(manga_id, languages, limit=10)
        known = self.store.slots(manga_id, manga["preferred_language"])
        if queued >= 10 or all(
            slot_key(item) in known for item in self._missing(manga_id)
        ):
            return queued
        # The preferred language was already searched. Every other language
        # of an already-configured source is searched in this pass. The
        # library language profile is not a search filter, and it is not a
        # second target language. Discovery keeps each source's language and
        # does not monitor those releases as native downloads.
        search = await self._source_languages_after_preferred(manga, languages)
        for language in search:
            if not self.enabled(self.database.get_manga(manga_id)):
                return queued
            try:
                await self.release_sources.discover_and_refresh(
                    manga_id, monitor_new=False, language=language
                )
            except (ProviderRequestError, httpx.HTTPError):
                logger.warning("Translation source discovery temporarily unavailable")
        queued += await self._queue_sources(manga_id, languages, limit=10 - queued)
        if self.acquisition is not None:
            discovery = set(self.settings.translation_discovery_language_codes)
            queued += await self.acquisition.hunt(
                manga_id, [code for code in languages if code in discovery]
            )
        return queued

    async def _source_languages_after_preferred(
        self, manga: dict, capable: list[str]
    ) -> list[str]:
        discovery = set(self.settings.translation_discovery_language_codes)
        preferred = str(manga.get("preferred_language") or "").casefold()
        wide = [code for code in capable if code in discovery and code != preferred]
        configured = await self._configured_source_languages()
        if configured is None:
            # The source catalogue could not be listed. Keep walking every
            # capable language, a few per pass, instead of stopping at the
            # library language.
            return self.store.discovery_batch(str(manga["id"]), wide)
        direct = [
            code
            for code in source_languages_to_search(manga, configured, capable=capable)
            if code in discovery
        ]
        # Languages without an enabled source are still searched while
        # translation is on, a few per pass, so a series that only exists in
        # another language is found without installing more extensions.
        rest = [code for code in wide if code not in direct]
        return direct + self.store.discovery_batch(str(manga["id"]), rest)

    async def _configured_source_languages(self) -> list[str] | None:
        """Languages of sources the operator has already enabled.

        ``None`` means the catalogue could not be asked. An empty list means
        it was asked and no enabled source reported a language.
        """

        cached = getattr(self, "_configured_language_cache", None)
        now = time.monotonic()
        if cached is not None and now - cached[0] < 600:
            return list(cached[1])
        providers = getattr(self.release_sources, "providers", None)
        if not isinstance(providers, dict):
            return None
        catalogs = [
            catalog
            for provider in providers.values()
            if callable(catalog := getattr(provider, "source_catalog", None))
        ]
        if not catalogs:
            return None
        found: list[str] = []
        saw_catalog = False
        for catalog in catalogs:
            try:
                listed = await catalog(
                    tuple(self.settings.translation_discovery_language_codes)
                )
            except Exception as error:  # noqa: BLE001 - one provider must not hide the others
                logger.warning(
                    "Configured source languages unavailable (%s)",
                    type(error).__name__,
                )
                continue
            if not isinstance(listed, list):
                continue
            saw_catalog = True
            for item in listed:
                if not isinstance(item, dict) or not item.get("enabled", True):
                    continue
                code = str(item.get("language") or "").strip().casefold()
                if code and code not in found:
                    found.append(code)
        if not saw_catalog:
            return None
        self._configured_language_cache = (now, found)
        return found

    async def _queue_sources(
        self, manga_id: str, languages: list[str], *, limit: int
    ) -> int:
        async with self.service._mutation_lock:
            self.service.assert_mutations_allowed()
            manga = self.database.get_manga(manga_id)
            if not self.enabled(manga):
                return 0
            blocked = self.database.blocked_releases(manga_id)
            candidates = [
                source
                for source in self.database.list_all_chapters(manga_id)
                if eligible_source(source, languages) and source["id"] not in blocked
            ]
            candidates.sort(key=lambda source: source_rank(source, manga))
            existing = self.store.slots(manga_id, manga["preferred_language"])
            queued = 0
            for missing in self._missing(manga_id):
                key = slot_key(missing)
                if key in existing:
                    continue
                source = next(
                    (item for item in candidates if slot_key(item) == key), None
                )
                if source is None:
                    continue
                self.store.create(manga_id, source, manga["preferred_language"])
                existing.add(key)
                queued += 1
                if queued >= limit:
                    break
        return queued

    def _missing(self, manga_id: str) -> list[dict]:
        # A native release still queued or obtainable always wins, even if the
        # foreign edition was discovered first. Wanted also respects slot overrides.
        entry = next(
            (
                item
                for item in self.service.list_wanted()
                if item["manga"]["id"] == manga_id
            ),
            None,
        )
        if not entry:
            return []
        if any(
            job["status"] not in {"failed", "imported", "rejected", "cancelled"}
            and not (job.get("language_evidence") or {}).get("translation_request")
            for job in self.database.list_torrent_downloads(
                manga_id=manga_id, limit=500
            )
        ):
            return []
        return [
            item
            for item in entry["chapters"]
            if (item.get("expected") or item.get("blocked"))
            and not item.get("queue_job_id")
        ]

    async def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._run(), name="tankarr-translation")

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def _run(self):
        while True:
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 - an optional integration must not stop monitoring
                logger.warning(
                    "Translation queue temporarily unavailable (%s)", type(exc).__name__
                )
            await asyncio.sleep(15)

    async def tick(self):
        if self.settings.restored_safe_mode:
            return
        await self.flush_cancellations()
        if not self.configured():
            return
        async with self.lock:
            self.service.assert_mutations_allowed()
            active = self.store.list(active=True)
            # Hook capacity is operator-controlled; native processing retains
            # its existing limit. Hooks enforce per-worker resource limits.
            active.sort(
                key=lambda job: (
                    2
                    if job["status"] == "waiting_native"
                    else int(job["status"] == "queued"),
                    job["created_at"],
                )
            )
            now = time.monotonic()
            active_attempts = {(job["id"], job["attempts"]) for job in active}
            self._retry_after = {
                key: deadline
                for key, deadline in self._retry_after.items()
                if key in active_attempts and deadline > now
            }
            for key in self._failures.keys() - active_attempts:
                del self._failures[key]
            self._resubmit &= active_attempts
            # A busy or offline worker must not keep the same jobs at the head
            # of every pass. Retry them after other eligible work; when there is
            # no other work, the first retry keeps the normal cadence.
            active.sort(
                key=lambda job: (job["id"], job["attempts"]) in self._retry_after
            )
            if self.settings.translation_backend == "hook":
                await self._process_hooks(active)
            else:
                ready = [
                    job
                    for job in active
                    if not self._backing_off((job["id"], job["attempts"]), now)
                ]
                for job in ready[:2]:
                    await self._process_attempt(job)
            if self.acquisition is not None:
                await self.acquisition.finish_sources()

    async def _process_hooks(self, active):
        pending = {}
        visited = set()
        first_pass = True
        try:
            while True:
                # A passing guard (library organization, recovery check) or a
                # busy database must not cancel hooks that already own remote
                # work: they keep running and only new admissions wait.
                try:
                    self.service.assert_mutations_allowed()
                    admit = True
                except Exception as exc:  # noqa: BLE001 - transient by design; retried next wake-up
                    admit = False
                    logger.warning(
                        "Translation hooks keep running; new attempts wait (%s)",
                        type(exc).__name__,
                    )
                if (
                    not self.configured()
                    or self.settings.restored_safe_mode
                    or self.settings.translation_backend != "hook"
                ):
                    return
                current = {(job["id"], job["attempts"]) for job in active}
                if admit:
                    for task, key in pending.items():
                        if key not in current:
                            task.cancel()
                running_ids = {key[0] for key in pending.values()}
                now = time.monotonic()
                capacity = (
                    max(0, self.settings.translation_hook_concurrency - len(pending))
                    if admit
                    else 0
                )
                for job in active:
                    key = (job["id"], job["attempts"])
                    deadline = self._retry_after.get(key)
                    if not capacity:
                        break
                    if job["id"] in running_ids:
                        continue
                    if key in visited and (deadline is None or deadline > now):
                        continue
                    if not first_pass and deadline is not None and deadline > now:
                        continue
                    if self._backing_off(key, now):
                        continue
                    self._retry_after.pop(key, None)
                    task = asyncio.create_task(self._process_attempt(job))
                    pending[task] = key
                    visited.add(key)
                    running_ids.add(job["id"])
                    capacity -= 1
                first_pass = False
                if not pending:
                    return
                # Refill a released slot without waiting for the longest book.
                # A bounded wake-up also notices newly queued work and retries
                # unavailable workers while another book is still processing.
                done, _ = await asyncio.wait(
                    pending, timeout=15, return_when=asyncio.FIRST_COMPLETED
                )
                finished = set()
                for task in done:
                    finished.add(pending.pop(task))
                    with suppress(asyncio.CancelledError):
                        await task
                try:
                    active = self.store.list(active=True)
                except Exception as exc:  # noqa: BLE001 - keep the last known queue until the store answers
                    logger.warning(
                        "Translation queue listing deferred (%s)", type(exc).__name__
                    )
                    continue
                remaining = {(job["id"], job["attempts"]) for job in active}
                if finished - remaining and self.acquisition is not None:
                    try:
                        await self.acquisition.finish_sources()
                    except Exception as exc:  # noqa: BLE001 - retried by the next tick
                        logger.warning(
                            "Translated source completion deferred (%s)",
                            type(exc).__name__,
                        )
                active.sort(
                    key=lambda job: (
                        (job["id"], job["attempts"]) in self._retry_after,
                        # Retry the longest-waiting attempt first. Otherwise
                        # early jobs can repeatedly overtake later retries
                        # while another book keeps this loop running.
                        self._retry_after.get((job["id"], job["attempts"]), 0.0),
                        job["status"] == "waiting_native",
                        job["status"] == "queued",
                        job["created_at"],
                    )
                )
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def _backing_off(self, key: tuple[str, int], now: float) -> bool:
        """Whether an attempt that failed more than once must still wait."""
        return (
            self._retry_after.get(key, 0.0) > now
            and sum(self._failures.get(key, {}).values()) > 1
        )

    def _retry_later(
        self,
        job: dict,
        problem: str,
        kind: str = "outage",
        *,
        longest: float = MAX_RETRY_DELAY,
    ):
        """Wait longer after each failure, and stop at the limit of its kind."""
        key = (job["id"], job["attempts"])
        counts = self._failures.setdefault(key, Counter())
        counts[kind] += 1
        failures = counts[kind]
        self._retry_after[key] = time.monotonic() + min(
            longest, RETRY_DELAY * 2 ** min(failures - 1, 10)
        )
        limit = FAILURE_LIMITS.get(kind)
        if limit is not None and failures >= limit:
            self._update_attempt(
                job,
                status="failed",
                message=f"{problem}; stopped after {failures} failures",
            )
        else:
            self._update_attempt(job, message=f"{problem}; retrying automatically")

    async def _process_attempt(self, job: dict):
        """Run one attempt. Whatever goes wrong stays inside this job."""
        key = (job["id"], job["attempts"])
        try:
            await self._run_attempt(job)
        except Exception as exc:  # noqa: BLE001 - deleted series, or a busy database while recording a failure
            logger.warning("Translation job deferred (%s)", type(exc).__name__)
            self._failures.setdefault(key, Counter())["error"] += 1
            self._retry_after[key] = max(
                self._retry_after.get(key, 0.0), time.monotonic() + RETRY_DELAY
            )

    async def _run_attempt(self, job: dict):
        endpoint = (
            "Translation processor"
            if self.settings.translation_processor_url
            or self.settings.translation_backend != "auto"
            else "AI provider"
        )
        waiting = f"Waiting for {endpoint.lower()}"
        key = (job["id"], job["attempts"])
        self._retry_after.pop(key, None)
        try:
            await self.process(job)
            # A processor that answers may still be running the same page again.
            runs = self._failures.pop(key, Counter())["run"]
            if runs:
                self._failures[key] = Counter(run=runs)
        except WorkerInterrupted as exc:
            self._retry_later(job, str(exc), "run")
        except WorkerUnavailable as exc:
            self._retry_later(job, str(exc), longest=MAX_WORKER_RETRY_DELAY)
        except (LocalTranslationError, WorkerReviewRequired) as exc:
            self._update_attempt(job, status="failed", message=str(exc))
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in {401, 402}:
                self._retry_later(
                    job,
                    f"{endpoint} refused the account (HTTP {status}); check its settings",
                )
            elif status in OUTAGE_STATUSES:
                self._retry_later(job, f"{waiting} (HTTP {status})")
            elif 400 <= status < 500:
                self._update_attempt(
                    job,
                    status="failed",
                    message=f"{endpoint} rejected the request (HTTP {status}); check its settings before retrying",
                )
            else:
                self._retry_later(job, f"{waiting} (HTTP {status})", "call")
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            self._retry_later(job, waiting)
        except httpx.HTTPError:
            self._retry_later(job, waiting, "call")
        except TimeoutError:
            self._retry_later(
                job, "The translation worker reached its time limit", "run"
            )
        except OSError:
            self._retry_later(job, waiting)
        except RecoveryBlocked:
            self._retry_later(
                job,
                "Waiting for library maintenance to finish",
                longest=MAX_WORKER_RETRY_DELAY,
            )
        except (
            ValueError,
            KeyError,
            zipfile.BadZipFile,
            ProviderRequestError,
        ) as exc:
            if isinstance(exc, ProviderUnavailableError) or (
                getattr(exc, "transient", False) is True
            ):
                self._retry_later(job, "Waiting for the source of this release")
                return
            self._update_attempt(
                job,
                status="failed",
                message="Translation or archive validation failed; retry after checking the processor",
            )
        except Exception as exc:  # noqa: BLE001 - an unknown error is this job's problem only
            logger.warning("Translation attempt failed (%s)", type(exc).__name__)
            self._retry_later(
                job,
                f"Unexpected translation error ({type(exc).__name__})",
                "error",
            )

    def can_redo(self, job: dict) -> bool:
        """A finished job whose translation is not in the library may run again."""
        if job["status"] in {"failed", "cancelled"}:
            return True
        if job["status"] != "completed":
            return False
        try:
            release = self.database.get_chapter(job["result_chapter_id"] or "")
        except KeyError:
            return True
        return not release.get("downloaded")

    def has_source(self, job: dict) -> bool:
        """Whether the archive of this job can still be read or downloaded."""
        source = job["source"]
        try:
            if matches_slot(self.database.get_chapter(source["id"]), job["slot_key"]):
                return True
        except KeyError:
            pass  # An uploaded or torrent archive exists only in staging.
        if not (self.directory(job) / "source.cbz").is_file():
            return False
        # Book numbers mean other books in another edition: assign it again.
        edition = self.database.get_manga(
            job["manga_id"], include_logical_counts=False
        ).get("edition_book_count")
        return (
            job["slot_key"].startswith("chapter:")
            or source.get("target_edition_book_count", edition) == edition
        )

    def cancel_job(self, job, message=None):
        current = self.store.get(job["id"])
        if current["attempts"] != job["attempts"] or current["status"] == "completed":
            return current
        remote = (
            self.settings.translation_backend == "auto"
            and self.settings.translation_processor_url
        )
        if message is None:
            message = (
                "Cancelled; remote cancellation requested"
                if remote
                else "Cancelled; stopping local processing"
            )
        result = self.store.update(
            job["id"],
            expected_attempt=job["attempts"],
            status="cancelled",
            message=message,
        )
        if remote:
            base = validate_translation_url(remote)
            remote_id = f"{job['id']}-{job['attempts']}"
            root = self.settings.staging_dir / "translations" / "cancel-requests"
            root.mkdir(parents=True, exist_ok=True)
            path = root / (remote_id + ".json")
            partial = path.with_suffix(".partial")
            partial.write_text(json.dumps({"remote_id": remote_id, "base": base}))
            partial.chmod(0o600)
            partial.replace(path)
        return result

    async def flush_cancellations(self):
        root = self.settings.staging_dir / "translations" / "cancel-requests"
        if not root.exists() or not self.settings.translation_processor_url:
            return
        base = validate_translation_url(self.settings.translation_processor_url)
        headers = (
            {"Authorization": f"Bearer {self.settings.translation_processor_token}"}
            if self.settings.translation_processor_token
            else {}
        )
        async with async_client(
            headers=headers, timeout=10, follow_redirects=False
        ) as client:
            requests = []
            for path in root.glob("*.json"):
                try:
                    request = json.loads(path.read_text())
                    # Never send a new processor's credential to a previous endpoint.
                    if request["base"] == base:
                        requests.append((path, {"remote_id": request["remote_id"]}))
                except (OSError, ValueError, KeyError, TypeError):
                    logger.warning("Ignoring an unreadable translation cancellation")
                    with suppress(OSError):
                        path.replace(path.with_suffix(".invalid"))
            for path, request in requests[:20]:
                try:
                    response = await client.delete(
                        f"{base}/jobs/{request['remote_id']}"
                    )
                    if response.status_code != 404:
                        response.raise_for_status()
                except httpx.HTTPError:
                    continue
                path.unlink(missing_ok=True)

    async def _current_async(self, job: dict) -> dict | None:
        # A series can have thousands of releases. Read the queue projection
        # off the serving loop, then verify the attempt before updating it.
        releases = await asyncio.to_thread(
            self.database.list_queue_chapters, job["manga_id"], job["target_language"]
        )
        return self._current(job, releases=releases)

    def _current(self, job: dict, *, releases: list[dict] | None = None) -> dict | None:
        current = self.store.get(job["id"])
        if current["attempts"] != job["attempts"] or current["status"] in {
            "cancelled",
            "failed",
            "completed",
        }:
            return None
        manga = self.database.get_manga(job["manga_id"], include_logical_counts=False)
        if not self.enabled(manga):
            return None
        if manga["preferred_language"] != job["target_language"]:
            self.cancel_job(job, "Series language changed")
            return None
        if "target_edition_book_count" in job["source"] and job["source"][
            "target_edition_book_count"
        ] != manga.get("edition_book_count"):
            self.cancel_job(
                job,
                "Managed edition changed; assign the source to the correct book again",
            )
            return None
        if releases is None:
            releases = self.database.list_queue_chapters(
                manga["id"], job["target_language"]
            )
        for owned in releases:
            if owned.get("downloaded") and matches_slot(owned, job["slot_key"]):
                own_result = owned["id"] == f"translated:{job['id']}"
                self._update_attempt(
                    job,
                    status="completed" if own_result else "cancelled",
                    result_chapter_id=owned["id"] if own_result else None,
                    message="Imported"
                    if own_result
                    else "A release is already in the library",
                )
                if not own_result:
                    self.cancel_job(job, "A release is already in the library")
                return None
        blocked = self.database.blocked_releases(manga["id"])
        if any(
            release["id"] not in blocked
            and release.get("provider") in self.service.providers
            and release.get("provider") not in {"local", "catalogue"}
            and release.get("numbering_status", "mapped") == "mapped"
            and matches_slot(release, job["slot_key"])
            for release in releases
        ):
            self._update_attempt(
                job,
                status="waiting_native",
                message="Waiting for the available release in the requested language",
            )
            return None
        return manga

    async def _prepare(self, job: dict, manga: dict) -> Path | None:
        directory = self.directory(job)
        source_file = directory / "source.cbz"
        if source_file.exists():
            return source_file
        source = self.database.get_chapter(job["source"]["id"])
        if source["id"] in self.database.blocked_releases(job["manga_id"]):
            raise ValueError("Source release is blocked")
        if (
            source["manga_id"] != job["manga_id"]
            or source["language"] != job["source"]["language"]
            or slot_key(source) != job["slot_key"]
        ):
            raise ValueError("Source identity changed")
        self._update_attempt(
            job,
            status="preparing",
            message="Downloading the source edition for translation",
        )
        pages_dir = directory / "input-pages"
        pages_dir.mkdir(parents=True, exist_ok=True)

        async def progress(done, total):
            self._update_attempt(
                job, message=f"Downloading source: {done}/{total} pages"
            )

        if source.get("downloaded") and source.get("library_path"):
            path = self.service._recorded_library_path(
                source["library_path"],
                self.service._series_root(str(source["manga_id"])),
            )
            pages = await asyncio.to_thread(
                self.importer._extract_pages, path, pages_dir
            )
        else:
            pages = await self.service.provider_for(source["provider"]).download_pages(
                source["id"],
                pages_dir,
                progress,
                concurrency=self.settings.download_concurrency,
            )
        if await self._current_async(job) is None:
            return None
        # Reuse import limits and image geometry checks for downloaded pages too.
        checked = await asyncio.to_thread(
            self.importer._extract_pages, pages_dir, directory / "checked-input"
        )
        if await self._current_async(job) is None:
            return None
        if len(checked) != len(pages):
            raise ValueError("Source page count changed")
        await asyncio.to_thread(
            package_cbz_validated, source_file, checked, manga, source
        )
        return source_file

    async def process(self, job: dict):
        manga = await self._current_async(job)
        if manga is None:
            return
        source = await self._prepare(job, manga)
        if source is None or await self._current_async(job) is None:
            return
        if self.settings.translation_backend != "auto":
            await self._process_worker(job, source)
            return
        if not self.settings.translation_processor_url:
            await self._process_local(job, source)
            return
        base = validate_translation_url(self.settings.translation_processor_url)
        headers = (
            {"Authorization": f"Bearer {self.settings.translation_processor_token}"}
            if self.settings.translation_processor_token
            else {}
        )
        remote_id = f"{job['id']}-{job['attempts']}"
        url = f"{base}/jobs/{remote_id}"
        async with async_client(
            headers=headers, timeout=60, follow_redirects=False
        ) as client:
            response = await client.get(url)
            if await self._current_async(job) is None:
                return
            if response.status_code == 404:
                response = await client.put(
                    url + "/source",
                    content=file_chunks(source),
                    headers={
                        "Content-Type": "application/zip",
                        "Content-Length": str(source.stat().st_size),
                    },
                )
                response.raise_for_status()
                if await self._current_async(job) is None:
                    return
                source_hash = await asyncio.to_thread(sha256, source)
                if await self._current_async(job) is None:
                    return
                response = await client.post(
                    url,
                    json=self._worker_request(job, source_hash),
                )
                response.raise_for_status()
            else:
                response.raise_for_status()
            result = response.json()
            key = (job["id"], job["attempts"])
            if (
                result.get("status") == "failed"
                and processor_failure(result).get("retryable") is True
            ):
                if key not in self._resubmit:
                    self._resubmit.add(key)
                    raise (
                        WorkerInterrupted
                        if processor_failure(result).get("code") == "translation_failed"
                        else WorkerUnavailable
                    )("The translation processor was interrupted")
                # The wait is over. The same ID keeps the finished pages.
                self._resubmit.discard(key)
                response = await client.post(
                    url,
                    json=self._worker_request(
                        job, await asyncio.to_thread(sha256, source)
                    ),
                )
                response.raise_for_status()
                result = response.json()
            if processor_failure(result).get("code") == "page_review_required":
                raise WorkerReviewRequired
            if result.get("status") in {"failed", "cancelled", "cancelling"}:
                raise ValueError("Processor failed")
            if result.get("status") not in {"queued", "running", "completed"}:
                raise ValueError("Invalid processor status")
            if await self._current_async(job) is None:
                return
            self._update_attempt(
                job,
                status="processing",
                message="OCR and translation in progress"
                if result["status"] == "running"
                else "Waiting for translation processor",
            )
            if result.get("status") != "completed":
                return
            output = self.attempt_directory(job) / "result.cbz"
            partial = output.with_suffix(".partial")
            try:
                async with client.stream("GET", url + "/result") as stream:
                    stream.raise_for_status()
                    total = 0
                    with partial.open("wb") as handle:
                        async for chunk in stream.aiter_bytes(1024 * 1024):
                            if await self._current_async(job) is None:
                                return
                            total += len(chunk)
                            if total > self.settings.import_max_expanded_bytes:
                                raise ValueError(
                                    "Translation result exceeds import limit"
                                )
                            await asyncio.to_thread(handle.write, chunk)
                if await self._current_async(job) is None:
                    return
                partial.replace(output)
            finally:
                partial.unlink(missing_ok=True)
        await self._publish(job, output, source)

    def _worker_request(self, job: dict, source_hash: str):
        request = {
            "source_sha256": source_hash,
            "source_language": job["source"]["language"],
            "target_language": job["target_language"],
            "ai": {
                "base_url": validate_translation_url(self.settings.translation_ai_url),
                "model": self.settings.translation_ai_model,
                "api_key": self.settings.translation_ai_api_key,
            },
        }
        if (
            self.settings.translation_vision_url
            and self.settings.translation_vision_model
        ):
            request["vision"] = {
                "base_url": validate_translation_url(
                    self.settings.translation_vision_url
                ),
                "model": self.settings.translation_vision_model,
                "api_key": self.settings.translation_vision_api_key,
            }
        return request

    def _worker_name(self):
        if self.settings.translation_backend == "mit":
            return "mit"
        return self.settings.translation_hook or ""

    async def _process_worker(self, job: dict, source: Path):
        name = self._worker_name()
        backend = self.settings.translation_backend
        hook_directory = self.settings.translation_hook_directory
        environment = None
        if backend == "mit":
            mit_worker = self.settings.translation_mit_worker
            executable = worker_executable(mit_worker.parent, mit_worker.name)
            environment = {
                key: str(value)
                for key, value in {
                    "TANKARR_MIT_ENGINE_ROOT": self.settings.mit_engine_root
                    or self.settings.data_dir / "mit/engine",
                    "TANKARR_MIT_ENGINE_REVISION": self.settings.mit_engine_revision,
                    "TANKARR_MIT_ENGINE_PYTHON": self.settings.mit_engine_python,
                    "TANKARR_MIT_VENV": self.settings.mit_venv
                    or self.settings.data_dir / "mit/venv",
                    "TANKARR_MIT_SETUP_PYTHON": self.settings.mit_setup_python,
                    "TANKARR_MIT_CONFIG": self.settings.mit_config,
                    "TANKARR_MIT_GPU": str(self.settings.mit_gpu).lower(),
                }.items()
                if value is not None
            }
        else:
            executable = worker_executable(hook_directory, name)
        directory = self.attempt_directory(job)
        output = directory / "worker-result.cbz"
        source_hash = await asyncio.to_thread(sha256, source)
        request = self._worker_request(job, source_hash)
        envelope = {
            **request,
            "protocol_version": 1,
            "event": "translation.requested",
            "job_id": job["id"],
            "attempt": job["attempts"],
            "manga_id": job["manga_id"],
            "source_path": str(source.resolve()),
            "result_path": str(output.absolute()),
            "checkpoint_directory": str((directory / "worker-checkpoints").resolve()),
        }
        cancel_marker = directory / "worker-checkpoints" / "cancel-requested"
        if await self._current_async(job) is None:
            return
        output.unlink(missing_ok=True)
        output.with_suffix(".failure.json").unlink(missing_ok=True)
        cancel_marker.unlink(missing_ok=True)
        self._update_attempt(
            job,
            status="processing",
            message="Translation worker is processing this source",
        )

        def settings_match():
            return (
                self.settings.translation_backend == backend
                and self._worker_name() == name
                and self.settings.translation_hook_directory == hook_directory
                and self._worker_request(job, source_hash) == request
            )

        task = asyncio.create_task(
            run_worker(executable, envelope, environment=environment)
        )
        try:
            while not task.done():
                if (
                    self.settings.restored_safe_mode
                    or await self._current_async(job) is None
                    or not settings_match()
                ):
                    return
                await asyncio.wait({task}, timeout=0.5)
            try:
                await task
            except WorkerUnavailable as exc:
                if failure_code(output) == "translation_failed":
                    raise WorkerInterrupted(str(exc)) from None
                raise
            if not output.is_file() or output.is_symlink():
                raise ValueError("Translation worker did not produce an archive")
            if output.stat().st_size > self.settings.import_max_expanded_bytes:
                raise ValueError("Translation worker result exceeds the import limit")
            if not settings_match():
                return
            await self._publish(job, output, source, worker_request=request)
        finally:
            if not task.done():
                # A restart or a pause stops the hook in the same way. Only this
                # file tells it that nobody will ask for the attempt again.
                with suppress(OSError, ValueError):
                    if self._abandoned(job) or not settings_match():
                        cancel_marker.parent.mkdir(parents=True, exist_ok=True)
                        cancel_marker.touch()
                task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    def _abandoned(self, job: dict) -> bool:
        try:
            current = self.store.get(job["id"])
        except KeyError:
            return True
        return current["attempts"] != job["attempts"] or current["status"] in {
            "cancelled",
            "failed",
            "completed",
        }

    async def _process_local(self, job: dict, source: Path):
        output = self.attempt_directory(job) / "result.cbz"
        request = {
            "source_sha256": await asyncio.to_thread(sha256, source),
            "source_language": job["source"]["language"],
            "target_language": job["target_language"],
            "ai": {
                "base_url": validate_translation_url(self.settings.translation_ai_url),
                "model": self.settings.translation_ai_model,
                "api_key": self.settings.translation_ai_api_key,
            },
        }

        def progress(done, total):
            if self._current(job) is None:
                return
            self._update_attempt(
                job,
                status="processing",
                message=f"Local OCR and translation: {done}/{total} pages",
            )

        task = asyncio.create_task(translate_archive(source, output, request, progress))
        try:
            while not task.done():
                # Settings, cancellation and native arrivals take effect even
                # during a long provider request or Tesseract invocation.
                if (
                    self.settings.restored_safe_mode
                    or await self._current_async(job) is None
                    or self.settings.translation_processor_url
                    or self.settings.translation_backend != "auto"
                    or request["ai"]
                    != {
                        # Compared as it was sent: without a trailing slash,
                        # or every check called it changed and the job was
                        # started over without end.
                        "base_url": _sent_url(self.settings.translation_ai_url),
                        "model": self.settings.translation_ai_model,
                        "api_key": self.settings.translation_ai_api_key,
                    }
                ):
                    return
                await asyncio.wait({task}, timeout=0.5)
            await task
            await self._publish(job, output, source)
        finally:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _publish(
        self,
        job: dict,
        output: Path,
        source: Path,
        *,
        worker_request: dict | None = None,
    ):
        manga = await self._current_async(job)
        if manga is None:
            return
        pages = await asyncio.to_thread(
            self.importer._extract_pages,
            output,
            self.attempt_directory(job) / "output-pages",
        )
        source_info = await asyncio.to_thread(validate_cbz, source)
        if len(pages) != source_info["page_count"]:
            raise ValueError("Translated archive lost or added pages")
        with zipfile.ZipFile(output) as archive:
            info = archive.getinfo("translation.json")
            if info.file_size > MAX_RECEIPT_BYTES:
                raise ValueError("Translation receipt too large")
            receipt = json.loads(archive.read(info))
        if worker_request and (
            receipt.get("model") != worker_request["ai"]["model"]
            or receipt.get("vision_model")
            != worker_request.get("vision", {}).get("model")
        ):
            raise ValueError("Translation receipt does not match the selected models")
        reader_check = receipt.get("source_language_reader")
        if reader_check is not None and (
            not isinstance(reader_check, dict)
            or reader_check.get("unconfirmed_regions") != []
            or not isinstance(reader_check.get("regions"), list)
            or any(
                not isinstance(region, dict) or region.get("confirmed") is not True
                for region in reader_check["regions"]
            )
        ):
            raise ValueError("Translation source regions still require review")
        if (
            receipt.get("source_sha256") != source_info["sha256"]
            or receipt.get("source_language") != job["source"]["language"]
            or receipt.get("target_language") != job["target_language"]
            or receipt.get("page_count") != len(pages)
            or receipt.get("translated_regions", 0) < 1
            or receipt.get("untranslated_regions") != 0
            or receipt.get("detected_source_language")
            != job["source"]["language"].split("-")[0]
            or receipt.get("detected_target_language")
            != job["target_language"].split("-")[0]
        ):
            raise ValueError("Translation receipt does not match this job")
        vision_model = str(receipt.get("vision_model") or "")[:200]
        vision_note = f"; vision model {vision_model}" if vision_model else ""
        chapter = {
            **job["source"],
            "id": f"translated:{job['id']}",
            "provider": "translated",
            "language": job["target_language"],
            "pages": len(pages),
            "groups": ["Machine translation"],
            "notes": f"Machine translation {job['source']['language']} → {job['target_language']}; model {str(receipt.get('model') or 'unknown')[:200]}{vision_note}; source SHA-256 {source_info['sha256']}; job {job['id']}",
        }
        published = self.attempt_directory(job) / "published.cbz"
        _, archive_info = await asyncio.to_thread(
            package_cbz_validated, published, pages, manga, chapter
        )
        content_hash = await asyncio.to_thread(local_page_content_sha256, pages)
        async with self.service._mutation_lock:
            self.service.assert_mutations_allowed()
            if worker_request and (
                self.settings.translation_backend == "auto"
                or self._worker_request(job, source_info["sha256"]) != worker_request
            ):
                return
            if await self._current_async(job) is None:
                return
            self._update_attempt(
                job,
                status="importing",
                message="Importing the translated archive",
            )
            imported = await self.service._finish_import_thread(
                self.service._publish_external_import_locked,
                manga["id"],
                chapter,
                published,
                archive_info["sha256"],
                content_hash,
            )
            self._update_attempt(
                job,
                status="completed",
                message="Imported machine translation",
                result_chapter_id=imported["chapter"]["id"],
            )
        if not imported.pop("_already_imported", False):
            # The same "chapter imported" news a downloaded book sends.
            await self.service.notifier.chapter_imported(manga, imported["chapter"])
        await self.service._request_komga_reconciliation(True)
        await asyncio.to_thread(shutil.rmtree, self.directory(job), True)


def _sent_url(value: str | None) -> str | None:
    """The AI address as a request sends it (no trailing slash)."""

    if not value:
        return value
    try:
        return validate_translation_url(value)
    except ValueError:
        return value
