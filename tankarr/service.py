from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import shutil
import stat
import uuid
import zipfile
import zlib
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import chain
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any, Literal

import httpx

from tankarr import __version__, page_quality
from tankarr.archive import (
    IMAGE_SUFFIXES,
    ImportDurabilityError,
    count_archive_pages,
    fsync_directory,
    install_atomically,
    package_cbz_validated,
    publish_without_overwrite,
    read_comic_info,
    replace_comic_info,
    sha256,
    validate_cbz,
)
from tankarr.artwork_urls import series_artwork_url
from tankarr.catalogue import (
    CATALOGUE_PROVIDER,
    NO_REMOTE_PROVIDERS,
    catalogue_card,
    manga_from_record,
)
from tankarr.chapter_map import integer_chapter_total
from tankarr.chapter_mapping import (
    build_chapter_index,
    canonical_number,
    effective_edition_book_count,
    logical_release_key,
    volume_scoped_numbering,
)
from tankarr.comicinfo import build_comic_info
from tankarr.config import Settings
from tankarr.database import (
    ADOPTED_PROVIDER,
    Database,
    local_release_identity,
    local_series_identity,
)
from tankarr.failures import (
    LOCAL,
    OUTAGE_BLOCK,
    OUTAGE_BLOCK_CODES,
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
from tankarr.komga import KomgaClient
from tankarr.library_roots import (
    LibraryRoot,
    LibraryRoots,
    reader_key,
    split_reader_key,
)
from tankarr.metadata.correlations import CORRELATION_LABELS, correlation_url
from tankarr.metadata.publications import publication_metadata_key
from tankarr.monitoring import (
    BACKLOG_MONITOR_MODES,
    FUTURE_MONITOR_MODES,
    TERMINAL_PUBLICATION_STATUSES,
    evaluate_future_monitoring,
    normalize_monitor_mode,
    terminal_monitor_mode,
)
from tankarr.naming import (
    LIBRARY_NAMING_APPLIED_SETTING,
    LIBRARY_NAMING_FORMAT,
    LIBRARY_NAMING_VERSION,
    NamingTemplates,
    chapter_filename,
    final_library_path,
)
from tankarr.notify import Notifier
from tankarr.providers.base import (
    Provider,
    ProviderRequestError,
    ProviderUnavailableError,
)
from tankarr.read_model_cache import cache_now, next_publication
from tankarr.reader_scan import metadata_index_hook
from tankarr.redaction import redact_secrets
from tankarr.rooted_reader import RootedReader
from tankarr.series_category import series_category
from tankarr.series_summary import publication_summary
from tankarr.series_unit import normalize_series_unit, resolve_series_unit
from tankarr.source_circuit import source_gate_key
from tankarr.source_ranking import (
    beyond_chapter_limit,
    completed_chapter_limit,
    official_hosts,
    release_source_keys,
)
from tankarr.torrent_sources import EXTERNAL_IMPORT_PROVIDERS, TORRENT_IMPORT_PROVIDERS
from tankarr.unit_reconciliation import (
    misclassified_explicit_chapters,
    release_source,
    volume_numbered_providers,
)
from tankarr.wanted_recovery import SERIES_SLOT

logger = logging.getLogger(__name__)

#: The deletion guard's refusal when the reader's trash holds other records.
TRASH_DEBRIS_MARKER = "Refusing to empty Komga trash"
#: How often a deletion held back by such records asks for the library audit.
TRASH_DEBRIS_RETRY_SECONDS = 300.0

PRIMARY_SOURCE_FAILURE_NOTE = "tankarr:primary-source-request-failed"
SUPERSEDED_FILE_CHANGED = (
    "The file to replace changed after its import; it was left in the library"
)


class FutureMonitoringUnavailable(ValueError):
    pass


class AlreadyInLibrary(ValueError):
    def __init__(self, manga: dict[str, Any]):
        super().__init__(f"{manga['title']} is already in the library")
        self.manga_id = str(manga["id"])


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


@dataclass(frozen=True)
class _UpgradeProof:
    book: Path
    digest: str
    chapter_hashes: dict[str, str]
    book_id: str
    ranges: dict[str, tuple[int, int]]


class StaleVolumeDeletionError(RuntimeError):
    pass


class StaleMangaDeletionError(RuntimeError):
    pass


class MutationLock(asyncio.Lock):
    """An asyncio lock that refuses to wait for the task already holding it.

    The library lock is not re-entrant. Taking it twice in one task would hang
    that task, and with it every import and deletion, until a restart.
    """

    def __init__(self) -> None:
        super().__init__()
        self._holder: asyncio.Task[Any] | None = None

    async def acquire(self) -> Literal[True]:
        task = asyncio.current_task()
        if task is not None and self.locked() and self._holder is task:
            raise RuntimeError("The library lock is already held by this task")
        await super().acquire()
        self._holder = task
        return True

    def release(self) -> None:
        self._holder = None
        super().release()


class OrphanReviewStale(ValueError):
    """The untracked files are no longer the ones the operator reviewed."""


class RecoveryBlocked(RuntimeError):
    pass


class LocalImportConflict(RuntimeError):
    pass


def _chapter_int(release: dict[str, Any]) -> int | None:
    """The integer chapter a release or slot names, or None for specials."""

    raw = str(release.get("canonical_chapter") or release.get("chapter") or "").strip()
    if not raw:
        return None
    try:
        number = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if number != number.to_integral_value():
        return None
    return int(number)


class ExternalImportConflict(RuntimeError):
    pass


class LibraryRenameError(RuntimeError):
    """A library-wide rename failed; its files were moved back."""


class SeriesRenameError(RuntimeError):
    pass


class DegradedPagesError(RuntimeError):
    """The source served far less page than this work's chapters carry.

    Raised before packaging, so nothing unreadable ever reaches the library.
    It is a failure of the *release*, not of the infrastructure, which is what
    puts the slot through the normal failover: the release is blocked and the
    next preferred source is queued for the same chapter.
    """


# The container mount is the one root every installation has recorded at some
# point; roots from an earlier layout of a specific installation come from
# TANKARR_LEGACY_LIBRARY_ROOTS, never from this file.
LEGACY_LIBRARY_ROOTS = (Path("/library"),)
LOCAL_CONTENT_FINGERPRINT_VERSION = b"tankarr-local-pages-v1\0"
READER_ARTWORK_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
MANAGED_ARTWORK_SUFFIXES = {*READER_ARTWORK_SUFFIXES, ".tbn"}
# Naming templates the library files were last laid out with.


def _update_local_content_fingerprint(
    digest: Any, index: int, size: int, chunks: Any
) -> None:
    digest.update(f"{index}:{size}\0".encode())
    for chunk in chunks:
        digest.update(chunk)


def local_page_content_sha256(pages: list[Path]) -> str:
    """Hash ordered page payloads without archive timestamps or metadata."""

    digest = hashlib.sha256(LOCAL_CONTENT_FINGERPRINT_VERSION)
    for index, page in enumerate(pages, start=1):
        size = page.stat().st_size
        with page.open("rb") as handle:
            _update_local_content_fingerprint(
                digest,
                index,
                size,
                iter(lambda: handle.read(1024 * 1024), b""),
            )
    return digest.hexdigest()


@dataclass
class FileQuarantine:
    operation_id: str | None
    directory: Path | None
    manifest_path: Path | None
    moved: list[tuple[Path, Path]]
    missing: int
    source_parents: set[Path]
    disposition: str = "delete"
    retired_at: str | None = None


@dataclass
class LibraryRelocation:
    manga_id: str
    chapter_id: str
    recorded_library_path: str
    source: Path
    destination: Path
    digest: str
    job_path_updates: list[tuple[int, str, str]]
    adopt_existing: bool = False
    records_new_hash: bool = False


def catalogue_future_monitoring(manga: dict[str, Any]) -> tuple[bool, str]:
    """Catalogue works are always monitorable, like Sonarr series.

    An ended work is not frozen: a new chapter, volume or edition can still
    appear on the sources, and monitoring is what catches
    it. The status only lowers how often the work is refreshed.
    """

    status = str(manga.get("status") or "unknown").casefold()
    if status in TERMINAL_PUBLICATION_STATUSES:
        return (
            True,
            f"The catalogue marks this work as {status}; it is refreshed less often, and late releases are still picked up.",
        )
    return evaluate_future_monitoring(manga, [])


def _wanted_sort_key(item: dict[str, Any]) -> tuple[int, Decimal, Decimal]:
    """Numeric order for Wanted rows: volume then chapter, unparsable last."""

    def number(value: object) -> Decimal | None:
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None

    chapter = number(item.get("chapter"))
    volume = number(item.get("volume"))
    if chapter is None and volume is None:
        return (1, Decimal(0), Decimal(0))
    return (
        0,
        volume if volume is not None else Decimal(0),
        chapter if chapter is not None else Decimal(0),
    )


# MangaBaka is the identity of record for every work Tankarr manages.
IDENTITY_SOURCE_PRIORITY = ("mangabaka",)


def _unobtainable_volumes(
    attempts_by_slot: dict[str, list[dict[str, Any]]],
) -> set[int]:
    """Book slots the indexer hunt has asked for and could not take."""

    volumes: set[int] = set()
    for slot_key, attempts in attempts_by_slot.items():
        if not slot_key.startswith("volume:"):
            continue
        if any(
            str(item.get("channel")) == "indexer_book"
            and str(item.get("outcome")) in {"not_offered", "ambiguous", "error"}
            for item in attempts
        ):
            try:
                volumes.add(int(float(slot_key.split(":", 1)[1])))
            except ValueError:
                continue
    return volumes


def _release_source_key(release: dict[str, Any]) -> str:
    """The key that names one release's source for failure accounting."""

    keys = release_source_keys(release)
    return keys[0] if keys else ""


def _wanted_ranking_revision(
    source_keys: frozenset[str], demoted: frozenset[str], health: dict[str, int]
) -> tuple[Any, ...]:
    return (
        tuple(sorted(demoted & source_keys)),
        tuple(sorted((key, health[key]) for key in source_keys if key in health)),
    )


class TankarrService:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        provider: Provider | dict[str, Provider],
        komga: KomgaClient,
        notifier: Notifier | None = None,
    ):
        self.settings = settings
        self.database = database
        self._strict_provider_registry = isinstance(provider, dict)
        if isinstance(provider, dict):
            self.providers = provider
        else:
            self.providers = {getattr(provider, "name", "suwayomi"): provider}
        self.komga = komga
        self.notifier = notifier or Notifier(settings)
        self._local_fault: dict[str, Any] | None = None
        # When an import met a full additional folder, and the room it had.
        self._full_folders: dict[str, tuple[float, int]] = {}
        self._mutation_lock = MutationLock()
        self._komga_reconciliation_lock = asyncio.Lock()
        self._komga_refresh_lock = asyncio.Lock()
        self.import_artwork: Callable[[str, str, Path | None], None] | None = None
        self._komga_refresh_post_scan: (
            Callable[[], Awaitable[dict[str, Any]]] | None
        ) = None
        self._komga_refresh_completed_monotonic = monotonic()
        self.last_deletion_recovery: dict[str, Any] | None = None
        self.last_library_organization: dict[str, Any] | None = None
        self.last_komga_reconciliation: dict[str, Any] | None = None
        # When a deletion waited on rename debris in the reader's trash.
        self._trash_debris_purge_at = -1e12
        self.last_komga_library_alignment: dict[str, Any] | None = None
        self.last_komga_refresh: dict[str, Any] | None = None
        self._wanted_series_cache: dict[
            str, tuple[tuple[Any, ...], dict[str, Any] | None, float, frozenset[str]]
        ] = {}
        self._wanted_series_cache_lock = Lock()
        self._orphan_summary: tuple[float, dict[str, Any]] | None = None
        self.roots = LibraryRoots(settings, database)
        # Additional folders that were gone when deletions were recovered.
        # Their series stay closed until that recovery has run for them.
        self._roots_awaiting_recovery: set[str] = set()
        # Two first uses at once would each mint an identity for the library.
        self._library_identity_lock = Lock()

    @property
    def provider(self) -> Provider:
        """Default provider, kept for callers that predate multi-provider."""

        return self.providers.get("suwayomi") or next(iter(self.providers.values()))

    def provider_for(self, name: str | None) -> Provider:
        if name and name in self.providers:
            return self.providers[name]
        if name and self._strict_provider_registry:
            available = ", ".join(sorted(self.providers)) or "none"
            raise ProviderUnavailableError(
                f"Provider {name!r} is not configured (available: {available})"
            )
        return self.provider

    def assert_mutations_allowed(self, *, db_only: bool = False) -> None:
        if getattr(self.settings, "restored_safe_mode", False):
            raise RecoveryBlocked(
                "Tankarr mutations are disabled after restore until recovery preflight is confirmed"
            )
        recovery = self.last_deletion_recovery
        if recovery is not None and recovery.get("recovery_blocked"):
            if db_only and not recovery.get("library_available", False):
                # Explicitly keeping files is a DB-only operation and remains useful
                # while a known library mount is offline.
                return
            raise RecoveryBlocked(
                "Tankarr mutations are disabled until deletion recovery is resolved"
            )
        organization = self.last_library_organization
        if (
            organization is not None
            and organization.get("organization_blocked")
            and not db_only
        ):
            raise RecoveryBlocked(
                "Tankarr mutations are disabled until library organization is resolved"
            )

    def _mark_recovery_blocked(self, warning: str) -> None:
        current = dict(self.last_deletion_recovery or {})
        warnings = list(current.get("warnings") or [])
        if warning not in warnings:
            warnings.append(warning)
        current.update(
            {
                "library_available": current.get("library_available", True),
                "rolled_back": int(current.get("rolled_back", 0)),
                "purged": int(current.get("purged", 0)),
                "files_deleted": int(current.get("files_deleted", 0)),
                "warnings": warnings,
                "scan_required": bool(current.get("scan_required", False)),
                "recovery_blocked": True,
            }
        )
        self.last_deletion_recovery = current

    def _future_monitoring_capability(
        self, manga: dict[str, Any], chapters: list[dict[str, Any]]
    ) -> tuple[bool, str]:
        manga_id = str(manga["id"])
        metadata = (self.database.get_series_metadata(manga_id) or {}).get("data") or {}
        signals = self.database.publication_signals(manga_id)
        publication = publication_summary(
            {**manga, "publication_signals": signals}, metadata
        )
        context = manga
        if publication["source"] == "mangabaka":
            context = {**manga, "status": publication["raw_status"]}
        return evaluate_future_monitoring(context, chapters)

    async def preview_manga(
        self,
        manga_id: str,
        language: str,
        provider_name: str | None = None,
        completeness_assessor: Callable[
            [dict[str, Any], list[dict[str, Any]], str, int],
            Awaitable[dict[str, Any]],
        ]
        | None = None,
    ) -> dict[str, Any]:
        provider = self.provider_for(provider_name)
        manga = await provider.get_manga(manga_id)
        manga["preferred_language"] = language
        chapters = await provider.list_chapters(manga_id, language)
        allowed, reason = self._future_monitoring_capability(manga, chapters)
        chapter_count = self._logical_chapter_count(chapters)
        result = {
            **manga,
            "preferred_language": language,
            "chapter_count": chapter_count,
            "latest_available_chapter": self._latest_chapter(chapters),
            "future_monitoring_allowed": allowed,
            "future_monitoring_reason": reason,
        }
        if completeness_assessor is not None:
            result["chapter_completeness"] = await completeness_assessor(
                manga, chapters, language, chapter_count
            )
        return result

    async def add_manga(
        self,
        manga_id: str,
        language: str,
        monitor_mode: str,
        provider_name: str | None = None,
        *,
        series_unit: str = "automatic",
        library_root: str | None = None,
    ) -> dict[str, Any]:
        self.assert_mutations_allowed()
        mode = normalize_monitor_mode(monitor_mode)
        provider = self.provider_for(provider_name)
        # The source answers before the lock is taken: a slow one must not
        # hold up imports, deletions and every other library change.
        manga = await provider.get_manga(manga_id)
        manga["preferred_language"] = language
        chapters = await provider.list_chapters(manga_id, language)
        allowed, reason = self._future_monitoring_capability(manga, chapters)
        if mode in FUTURE_MONITOR_MODES and not allowed:
            raise FutureMonitoringUnavailable(reason)
        async with self._mutation_lock:
            self.assert_mutations_allowed()
            folder = None
            try:
                self.database.get_manga(str(manga["id"]), include_logical_counts=False)
            except KeyError:
                # Only a new series is placed; one with files stays where it is.
                folder = self.roots.requested(
                    library_root, lambda: series_category(manga)
                )
            saved = self.database.upsert_manga(manga, language, mode)
            if folder is not None:
                self.roots.place(saved["id"], folder)
            # The operator's unit is saved with the series, before the first
            # search: the add-time backlog must not queue the other unit.
            chosen_unit = normalize_series_unit(series_unit)
            if chosen_unit:
                self.database.update_manga(
                    saved["id"], {"series_unit_override": chosen_unit}
                )
            self.database.upsert_chapters(
                manga_id,
                chapters,
                monitor_new=mode in BACKLOG_MONITOR_MODES,
            )
            self.database.set_future_monitoring_capability(
                manga_id, allowed=allowed, reason=reason
            )
            self.database.record_monitor_result(manga_id)
            return self.database.get_manga(saved["id"])

    async def add_catalogue_series(
        self,
        record: dict[str, Any],
        language: str,
        monitor_mode: str,
        *,
        series_unit: str = "automatic",
        library_root: str | None = None,
        together: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Add a work by catalogue identity; release sources are mapped later.

        ``together`` is called with the new id inside the transaction that adds
        the series; an error it raises leaves nothing behind.
        """

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            mode = normalize_monitor_mode(monitor_mode)
            manga = manga_from_record(record, language=language)
            allowed, reason = catalogue_future_monitoring(manga)
            for existing in self.database.list_manga():
                if (
                    existing.get("provider") == CATALOGUE_PROVIDER
                    and str(existing.get("source_id") or "") == manga["source_id"]
                ):
                    raise AlreadyInLibrary(existing)
            if mode in FUTURE_MONITOR_MODES and not allowed:
                raise FutureMonitoringUnavailable(reason)
            folder = self.roots.requested(
                library_root, lambda: series_category(manga, record)
            )
            with self.database.write_snapshot():
                saved = self.database.upsert_manga(manga, language, mode)
                if folder is not None:
                    self.roots.place(saved["id"], folder)
                chosen_unit = normalize_series_unit(series_unit)
                if chosen_unit:
                    self.database.update_manga(
                        saved["id"], {"series_unit_override": chosen_unit}
                    )
                self.database.set_future_monitoring_capability(
                    saved["id"], allowed=allowed, reason=reason
                )
                self.database.record_monitor_result(saved["id"])
                if together is not None:
                    together(str(saved["id"]))
            return self.database.get_manga(saved["id"])

    async def add_manual_series(
        self,
        record: dict[str, Any],
        language: str,
        monitor_mode: str,
        *,
        library_root: str | None = None,
    ) -> dict[str, Any]:
        """Create an empty local work; expected books are slots, never files."""
        from tankarr.models import AddManualMangaRequest

        request = AddManualMangaRequest.model_validate(
            {**record, "language": language, "monitor_mode": monitor_mode}
        )
        identity = local_series_identity(request.title, request.authors)
        async with self._mutation_lock:
            self.assert_mutations_allowed()
            for existing in self.database.list_manga():
                if (
                    local_series_identity(
                        existing.get("source_title") or existing["title"],
                        existing.get("source_authors") or existing.get("authors", []),
                    )
                    == identity
                ):
                    raise ValueError(f"{existing['title']} is already in the library")
            manga_id = f"local-{identity[:32]}"
            try:
                self.database.get_manga(manga_id)
            except KeyError:
                pass
            else:
                raise ValueError("Local series identity is already in use")
            by_issue = request.expected_unit == "issues"
            category = "comic" if by_issue else None
            manga = {
                "id": manga_id,
                "provider": "local",
                "title": request.title,
                "authors": request.authors,
                "description": request.description,
                "original_language": request.original_language,
                "year": request.year,
                "status": request.status,
                "last_chapter" if by_issue else "last_volume": str(
                    request.expected_book_count
                ),
                "available_languages": [request.language],
            }
            folder = self.roots.requested(
                library_root,
                lambda: (
                    category
                    or series_category(manga, {"content_kind": request.work_type})
                ),
            )
            self.database.upsert_manga(manga, request.language, request.monitor_mode)
            if folder is not None:
                self.roots.place(manga_id, folder)
            self.database.set_manual_metadata(
                manga_id, request.model_dump(exclude={"library_root"})
            )
            self.database.update_manga(
                manga_id,
                {
                    # An issue is a chapter of a comic everywhere in Tankarr.
                    "series_unit_override": "chapters" if by_issue else "volumes",
                    "expected_count_override": request.expected_book_count,
                    "expected_count_unit_override": "chapter" if by_issue else "volume",
                    "category_override": category,
                },
            )
            self.database.set_future_monitoring_capability(
                manga_id, allowed=False, reason="No download source linked yet"
            )
            self.database.record_monitor_result(manga_id)
            return self.database.get_manga(manga_id)

    ADOPTION_MIN_CONFIDENCE = 0.85

    def adopt_catalogue_identities(self) -> dict[str, Any]:
        """Local-import series that a metadata source identified (manual pin or
        a confident match) become catalogue works. Idempotent.

        MangaBaka is the identity of record; works it does not carry - English
        anthologies and one-off art books, typically - fall back to Comic Vine
        and then Google Books, so the series still gains a stable identity."""

        adopted: list[str] = []
        skipped: list[str] = []
        for manga in self.database.list_manga():
            if manga.get("provider") != "local" or manga.get("manual_metadata"):
                continue
            manga_id = str(manga["id"])
            metadata_row = self.database.get_series_metadata(manga_id)
            external = ((metadata_row or {}).get("data") or {}).get(
                "external_ids"
            ) or {}
            confidence_by_source = {
                str(record.get("source")): float(record.get("match_confidence") or 0)
                for record in self.database.list_metadata_source_records(manga_id)
            }
            weak = False
            for source_name in IDENTITY_SOURCE_PRIORITY:
                external_id = str(external.get(source_name) or "").strip()
                if not external_id:
                    continue
                confidence = confidence_by_source.get(source_name, 1.0)
                if confidence < self.ADOPTION_MIN_CONFIDENCE:
                    weak = True
                    continue
                if self.database.adopt_catalogue_identity(
                    manga_id,
                    external_id,
                    source_label=CORRELATION_LABELS.get(source_name, source_name),
                    source_url=correlation_url(source_name, external_id),
                ):
                    adopted.append(manga_id)
                break
            else:
                if weak:
                    skipped.append(str(manga["title"]))
        return {"adopted": adopted, "skipped": skipped}

    async def backfill_page_counts(self, manga_id: str, limit: int = 60) -> int:
        """Count the pages of library files that never recorded them.

        Files imported before Tankarr stored page counts, and books imported
        from disk, arrive without one; the series page shows the real count
        once it is known."""

        root = self._series_root(manga_id)
        updated = 0
        for release in self.database.list_releases_without_pages(manga_id, limit):
            try:
                archive = self._recorded_library_path(
                    str(release["library_path"]), root
                )
                pages = await asyncio.to_thread(count_archive_pages, archive)
            except Exception:  # noqa: BLE001 - a missing file is not an error here
                continue
            if self.database.set_release_pages(str(release["id"]), pages):
                updated += 1
        return updated

    def preview_catalogue(
        self, record: dict[str, Any], language: str
    ) -> dict[str, Any]:
        manga = manga_from_record(record, language=language)
        allowed, reason = catalogue_future_monitoring(manga)
        card = catalogue_card(record)
        return {
            **card,
            "preferred_language": language,
            "chapter_count": card.get("chapter_count")
            or card.get("latest_release_chapter"),
            "latest_available_chapter": None,
            "future_monitoring_allowed": allowed,
            "future_monitoring_reason": reason,
            "chapter_completeness": None,
            "suggested_unit": resolve_series_unit(manga, card, [])["unit"],
        }

    async def register_local_import_series(
        self, manga: dict[str, Any], language: str
    ) -> dict[str, Any]:
        """Resolve and register one canonical local series under the mutation lock."""

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            if manga.get("provider") != "local":
                raise ValueError("Local imports must use the local provider")
            identity = local_series_identity(
                manga.get("title"), manga.get("authors", [])
            )
            matches = [
                candidate
                for candidate in self.database.list_manga()
                if candidate.get("provider") in {"local", "catalogue"}
                and local_series_identity(
                    candidate.get("source_title") or candidate.get("title"),
                    candidate.get("authors", []),
                )
                == identity
            ]
            if len(matches) > 1:
                identifiers = ", ".join(sorted(str(item["id"]) for item in matches))
                raise LocalImportConflict(
                    "Multiple series have the same local-import title/author identity: "
                    f"{identifiers}. Merge or delete the duplicate series first."
                )

            resolved = dict(manga)
            if matches:
                current = matches[0]
                if current.get("provider") == "catalogue" or current.get(
                    "manual_metadata"
                ):
                    # Preserve an established catalogue or manual identity,
                    # including its monitoring and expected counts, while
                    # preparing another local book.
                    current["_local_import_target"] = True
                    return current
                resolved["id"] = current["id"]
                # A display-title override is intentionally separate from local
                # import identity. Preserve the canonical import title here;
                # Database.upsert_manga keeps the existing override untouched.
                resolved["title"] = current.get("source_title") or current["title"]
                resolved["authors"] = current.get("authors", [])
                resolved["description"] = current.get("description", "")
                resolved["cover_url"] = current.get("cover_url")
                resolved["available_languages"] = list(
                    dict.fromkeys(
                        [
                            *(current.get("available_languages") or []),
                            *(resolved.get("available_languages") or []),
                            language,
                        ]
                    )
                )
            else:
                try:
                    collision = self.database.get_manga(str(resolved["id"]))
                except KeyError:
                    collision = None
                if collision is not None:
                    raise LocalImportConflict(
                        "Deterministic local series ID collides with a different "
                        f"series: {collision['id']}"
                    )

            saved = self.database.upsert_manga(resolved, language, "none")
            if not matches:
                folder = self.roots.route(series_category(saved))
                if folder is not None:
                    self.roots.place(saved["id"], folder)
            self.database.set_future_monitoring_capability(
                saved["id"],
                allowed=False,
                reason="No download source linked yet",
            )
            return self.database.get_manga(saved["id"])

    @contextmanager
    def _book_publication(
        self, manga_id: str, chapter: dict, cover_source: Path | None = None
    ):
        """Keep the book ledger and its required cover records in one commit."""
        from tankarr.series_unit import is_volume_release

        volume = chapter.get("volume")
        if (
            not self.import_artwork
            or volume in (None, "")
            or not is_volume_release(chapter)
        ):
            yield
            return
        # Assembly and replacement already own a write snapshot.
        nested = getattr(self.database._read_snapshot, "connection", None) is not None
        with nullcontext() if nested else self.database.write_snapshot():
            yield
            self.import_artwork(manga_id, str(volume), cover_source)

    def _record_download(self, chapter_id: str, destination: Path, archive_sha256: str):
        chapter = self.database.get_chapter(chapter_id)
        with self._book_publication(chapter["manga_id"], chapter):
            self.database.mark_chapter_downloaded(
                chapter_id, destination, archive_sha256
            )

    async def publish_local_import(
        self,
        manga: dict[str, Any],
        chapter: dict[str, Any],
        staged_cbz: Path,
        archive_sha256: str,
        content_sha256: str,
        cover_source: Path | None = None,
    ) -> dict[str, Any]:
        """Publish a prepared local CBZ and its database ledger as one mutation."""

        async with self._mutation_lock:
            result = await self._finish_import_thread(
                self._publish_local_import_locked,
                manga,
                chapter,
                staged_cbz,
                archive_sha256,
                content_sha256,
                cover_source,
            )
        already_imported = bool(result.pop("_already_imported", False))
        if not already_imported:
            await self.notifier.chapter_imported(manga, result["chapter"])
        return result

    def _managed_local_import_candidate(
        self, manga_id: str, chapter: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], Path, str | None] | None:
        manga = self.database.get_manga(manga_id)
        if manga.get("provider") != "local":
            return None
        release_identity = local_release_identity(
            chapter.get("language"), chapter.get("volume"), chapter.get("chapter")
        )
        matches: list[dict[str, Any]] = []
        for candidate in self.database.list_all_chapters(manga_id):
            if candidate.get("provider") != "local":
                continue
            try:
                candidate_identity = local_release_identity(
                    candidate.get("language"),
                    candidate.get("volume"),
                    candidate.get("chapter"),
                )
            except ValueError:
                continue
            if candidate_identity == release_identity:
                matches.append(candidate)
        if len(matches) > 1:
            identifiers = ", ".join(sorted(str(item["id"]) for item in matches))
            raise LocalImportConflict(
                "Multiple local chapters have the same language/volume/chapter "
                f"identity: {identifiers}. Resolve the duplicate records first."
            )
        if not matches or not matches[0].get("downloaded"):
            return None
        existing = matches[0]
        recorded_path = existing.get("library_path")
        recorded_sha256 = str(existing.get("library_sha256") or "")
        raw_content_sha256 = str(existing.get("local_import_sha256") or "")
        content_sha256 = (
            raw_content_sha256 if self._valid_sha256(raw_content_sha256) else None
        )
        if not recorded_path or not self._valid_sha256(recorded_sha256):
            return None
        root = self._series_root(manga)
        recorded = self._recorded_library_path(str(recorded_path), root)
        if recorded.is_symlink() or not recorded.is_file():
            return None
        return existing, manga, recorded, content_sha256

    async def managed_local_import_probe(
        self, manga_id: str, chapter: dict[str, Any]
    ) -> dict[str, str | None] | None:
        """Return trusted ledger details for a potentially reusable slot."""

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            candidate = self._managed_local_import_candidate(manga_id, chapter)
            if candidate is None:
                return None
            _existing, _manga, recorded, content_sha256 = candidate
            return {"path": str(recorded), "content_sha256": content_sha256}

    async def reuse_managed_local_import(
        self,
        manga_id: str,
        chapter: dict[str, Any],
        source_content_sha256: str | None = None,
        *,
        archive_pages_match: bool = False,
    ) -> dict[str, Any] | None:
        """Return an occupied managed slot without reopening the import source.

        A library import is never an implicit replacement operation. Once the
        exact local language/volume/chapter slot has a tracked, hashed CBZ, the
        incoming item can be skipped safely: no source identity or filename is
        trusted to authorize overwriting that book. Missing, ambiguous, or
        incompletely-ledgered records deliberately fall through to the full
        content validation path.
        """

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            candidate = self._managed_local_import_candidate(manga_id, chapter)
            if candidate is None:
                return None
            existing, manga, recorded, expected_content_sha256 = candidate
            if archive_pages_match and expected_content_sha256 is None:
                expected_content_sha256 = await asyncio.to_thread(
                    self._local_cbz_content_sha256, recorded
                )
                existing = self.database.publish_local_chapter(
                    manga_id,
                    existing,
                    recorded,
                    str(existing["library_sha256"]),
                    expected_content_sha256,
                )
            if not archive_pages_match and (
                expected_content_sha256 is None
                or source_content_sha256 is None
                or not hmac.compare_digest(
                    expected_content_sha256, source_content_sha256
                )
            ):
                return None
            return {
                "chapter": existing,
                "path": str(recorded),
                "reused": True,
                "cover_url": manga.get("cover_url"),
            }

    @staticmethod
    async def _finish_import_thread(function, *args):
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        result = task.result()
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def publish_external_import(
        self,
        manga_id: str,
        chapter: dict[str, Any],
        staged_cbz: Path,
        archive_sha256: str,
        content_sha256: str,
    ) -> dict[str, Any]:
        """Publish one verified external book into an existing Tankarr series."""

        async with self._mutation_lock:
            # Keep staging and the mutation lock alive if the request closes
            # while its publication thread is still changing files.
            result = await self._finish_import_thread(
                self._publish_external_import_locked,
                manga_id,
                chapter,
                staged_cbz,
                archive_sha256,
                content_sha256,
            )
            manga = self.database.get_manga(manga_id)
        already_imported = bool(result.pop("_already_imported", False))
        if result.get("assembly_retirement"):
            result["assembly_retirement"][
                "komga_scan"
            ] = await self._request_komga_reconciliation(True)
        if not already_imported:
            await self.notifier.chapter_imported(manga, result["chapter"])
        return result

    def _publish_external_import_locked(
        self,
        manga_id: str,
        chapter: dict[str, Any],
        staged_cbz: Path,
        archive_sha256: str,
        content_sha256: str,
        *,
        revalidate: Callable[[], Any] | None = None,
    ) -> dict[str, Any]:
        """Publish a staged book; ``revalidate`` runs in the commit transaction."""

        self.assert_mutations_allowed()
        if chapter.get("provider") not in EXTERNAL_IMPORT_PROVIDERS:
            raise ValueError("Unsupported external import provider")
        if not self._valid_sha256(archive_sha256) or not self._valid_sha256(
            content_sha256
        ):
            raise ValueError("External import has an invalid SHA-256 ledger")
        manga = self.database.get_manga(manga_id)
        if chapter.get("language") != manga.get("preferred_language"):
            raise ExternalImportConflict(
                "Torrent release language differs from the series language profile"
            )
        if chapter.get("provider") == "translated":
            from tankarr.translation_policy import matches_slot, slot_key

            if not self.settings.translation_enabled:
                raise ExternalImportConflict("Translation fallback is disabled")
            for owned in self.database.list_chapters(manga_id, chapter["language"]):
                if (
                    owned.get("downloaded")
                    and owned["id"] != chapter["id"]
                    and matches_slot(owned, slot_key(chapter))
                ):
                    raise ExternalImportConflict(
                        "This slot already has an imported release"
                    )
        release_identity = local_release_identity(
            chapter.get("language"), chapter.get("volume"), chapter.get("chapter")
        )
        matches: list[dict[str, Any]] = []
        for candidate in self.database.list_all_chapters(manga_id):
            if candidate.get("provider") not in EXTERNAL_IMPORT_PROVIDERS:
                continue
            try:
                candidate_identity = local_release_identity(
                    candidate.get("language"),
                    candidate.get("volume"),
                    candidate.get("chapter"),
                )
            except ValueError:
                continue
            if candidate_identity == release_identity:
                matches.append(candidate)
        if len(matches) > 1:
            raise ExternalImportConflict(
                "Multiple external books already have the same language/volume/chapter"
            )
        imported_chapter = dict(chapter)
        existing = matches[0] if matches else None
        if existing is not None:
            imported_chapter["id"] = existing["id"]
        else:
            try:
                collision = self.database.get_chapter(str(imported_chapter["id"]))
            except KeyError:
                collision = None
            if collision is not None:
                raise ExternalImportConflict(
                    "Torrent chapter identity collides with another release"
                )

        from tankarr.assembly_provenance import assembly_provenance, proven_assembly

        if (
            existing is not None
            and existing.get("provider") == "translated"
            and imported_chapter.get("provider") != "translated"
        ):
            if revalidate is not None:
                raise ExternalImportConflict(
                    "Assembly upgrades require their own transaction"
                )
            return self._replace_assembled_import_locked(
                manga,
                existing,
                imported_chapter,
                staged_cbz,
                archive_sha256,
                content_sha256,
            )

        replacing_assembly = bool(
            existing is not None
            and imported_chapter.get("provider") not in {"assembled", "translated"}
            and str(imported_chapter.get("release_unit") or "volume") == "volume"
            and imported_chapter.get("chapter") in (None, "")
            and (
                proven_assembly(existing)
                or (
                    existing.get("provider") == "assembled"
                    and not existing.get("downloaded")
                    and assembly_provenance(existing.get("assembled_from"))
                )
            )
        )
        # A book built by hand (the lab's split from raws) whose size is off
        # the edition gives way to the edition's own copy of the same number:
        # the old file goes to the recycle bin with a receipt, as an assembly
        # does, never deleted outright.
        replacing_hand_built = bool(
            existing is not None
            and not replacing_assembly
            and existing.get("provider") == "manual"
            and existing.get("downloaded")
            and imported_chapter.get("provider") in TORRENT_IMPORT_PROVIDERS
            and str(imported_chapter.get("release_unit") or "volume") == "volume"
            and imported_chapter.get("chapter") in (None, "")
            and self._hand_built_book_off_edition(manga_id, existing)
        )
        # A better release of a book or chapter that was itself imported from
        # one: only the exact file the grab was decided against.
        replaces = imported_chapter.get("replaces")
        if replaces and not (
            existing is not None
            and existing.get("downloaded")
            and existing.get("provider") in TORRENT_IMPORT_PROVIDERS
            and existing.get("local_import_sha256") == replaces
        ):
            raise ExternalImportConflict(
                "The file this release was meant to replace has changed"
            )
        same_pages = replaces == content_sha256
        if replacing_assembly or replacing_hand_built or (replaces and not same_pages):
            return self._replace_assembled_import_locked(
                manga,
                existing,
                imported_chapter,
                staged_cbz,
                archive_sha256,
                content_sha256,
            )

        rebuilding_empty_volume_slot = bool(
            existing is not None
            and imported_chapter.get("provider") == "assembled"
            and not existing.get("downloaded")
            and (
                not existing.get("library_path")
                or not self._recorded_library_path(
                    str(existing["library_path"]), self._series_root(manga)
                ).exists()
            )
            and not self._confined_library_path(
                final_library_path(
                    self._series_root(manga), manga, imported_chapter, self._naming()
                ),
                self._series_root(manga),
            ).exists()
        )

        stored_content_sha256 = (
            str(existing.get("local_import_sha256") or "")
            if existing and not rebuilding_empty_volume_slot
            else ""
        )
        if stored_content_sha256 and not self._valid_sha256(stored_content_sha256):
            raise ExternalImportConflict("Existing external content ledger is invalid")
        if stored_content_sha256 and stored_content_sha256 != content_sha256:
            raise ExternalImportConflict(
                "A different external book already occupies this language/volume/chapter"
            )
        # This private staging artifact was fully validated while packaging.
        # Atomic installation verifies its supplied hash during the copy and
        # reads the durable destination back once, avoiding several extra full
        # passes over large omnibus archives on low-power hosts.
        staged_info = {
            "page_count": int(imported_chapter.get("pages") or 0),
            "size": staged_cbz.stat().st_size,
            "sha256": archive_sha256,
        }

        root = self._series_root(manga)
        destination = self._confined_library_path(
            final_library_path(root, manga, imported_chapter, self._naming()), root
        )
        self._assert_library_paths_not_shared(
            manga_id, {str(imported_chapter["id"])}, [destination]
        )
        if existing is not None and existing.get("downloaded"):
            recorded_path = existing.get("library_path")
            if not recorded_path:
                raise ExternalImportConflict(
                    "Downloaded external book has no library path"
                )
            recorded = self._recorded_library_path(str(recorded_path), root)
            if recorded.exists():
                state = recorded.lstat()
                archive_info = self._validate_matching_local_import(
                    recorded,
                    content_sha256,
                    stored_archive_sha256=existing.get("library_sha256"),
                    stored_content_sha256=stored_content_sha256 or None,
                )
                with self._external_publication(
                    manga_id, imported_chapter, recorded, state, revalidate
                ):
                    self.database.publish_external_chapter(
                        manga_id,
                        imported_chapter,
                        recorded,
                        archive_info["sha256"],
                        content_sha256,
                    )
                destination = self._organize_imported_chapter_locked(
                    str(imported_chapter["id"]), archive_info["sha256"]
                )
                return {
                    "chapter": self.database.get_chapter(str(imported_chapter["id"])),
                    "path": str(destination),
                    "reused": True,
                    "_already_imported": True,
                }
            if not stored_content_sha256:
                raise ExternalImportConflict(
                    "Downloaded external book is missing and has no content ledger"
                )

        destination_preexisted = destination.exists()
        if destination_preexisted:
            if existing is None:
                self._adopt_matching_metadata_less_external_import(
                    destination,
                    manga,
                    imported_chapter,
                    content_sha256,
                )
            state = destination.lstat()
            published_info = self._validate_matching_local_import(
                destination,
                content_sha256,
                stored_content_sha256=stored_content_sha256 or None,
            )
        else:
            install_atomically(staged_cbz, destination, expected_sha256=archive_sha256)
            published_info = staged_info
            state = destination.lstat()
        try:
            with self._external_publication(
                manga_id, imported_chapter, destination, state, revalidate
            ):
                self.database.publish_external_chapter(
                    manga_id,
                    imported_chapter,
                    destination,
                    published_info["sha256"],
                    content_sha256,
                )
        except Exception as exc:
            if not destination_preexisted:
                try:
                    destination.unlink(missing_ok=True)
                    fsync_directory(destination.parent)
                except OSError as cleanup_error:
                    raise ImportDurabilityError(
                        "Torrent import database publication failed and rollback failed: "
                        f"{cleanup_error}"
                    ) from exc
            raise
        destination = self._organize_imported_chapter_locked(
            str(imported_chapter["id"]), published_info["sha256"]
        )
        return {
            "chapter": self.database.get_chapter(str(imported_chapter["id"])),
            "path": str(destination),
            "reused": destination_preexisted,
            "_already_imported": False,
        }

    @contextmanager
    def _external_publication(
        self,
        manga_id: str,
        chapter: dict[str, Any],
        path: Path,
        checked: os.stat_result,
        revalidate: Callable[[], Any] | None,
    ):
        """Record a checked file, with the caller's last check in one commit."""

        if revalidate is None:
            with self._book_publication(manga_id, chapter):
                yield
            return
        with self.database.write_snapshot():
            revalidate()
            current = path.lstat()
            # Any write since the check moves the change time.
            if any(
                getattr(current, field) != getattr(checked, field)
                for field in (
                    "st_dev",
                    "st_ino",
                    "st_size",
                    "st_mtime_ns",
                    "st_ctime_ns",
                )
            ):
                raise ExternalImportConflict(
                    "The imported book changed after it was checked"
                )
            with self._book_publication(manga_id, chapter):
                yield

    def _hand_built_book_off_edition(
        self, manga_id: str, existing: dict[str, Any]
    ) -> bool:
        from tankarr.chapter_mapping import canonical_number, suspect_volume_reasons

        volume = canonical_number(existing.get("volume"))
        if volume is None:
            return False
        reasons = suspect_volume_reasons(
            self.database.list_all_chapters(manga_id),
            chapter_map=self.database.chapter_map(manga_id),
        )
        return "another edition or a wrong split" in str(reasons.get(str(volume)) or "")

    def _replace_assembled_import_locked(
        self,
        manga: dict[str, Any],
        existing: dict[str, Any],
        chapter: dict[str, Any],
        staged_cbz: Path,
        archive_sha256: str,
        content_sha256: str,
    ) -> dict[str, Any]:
        """Publish a real book before committing retirement of its assembly.

        Keep the replacement at a separate durable library path until the
        chapter ledger and deletion receipt commit together. Prepared-receipt
        recovery can then restore the old canonical path without colliding
        with a replacement published just before a crash.
        """

        if getattr(self.database._read_snapshot, "connection", None) is not None:
            raise ExternalImportConflict(
                "Assembly upgrades require their own transaction"
            )
        manga_id = str(manga["id"])
        chapter_id = str(existing["id"])
        root = self._series_root(manga)
        destination = self._confined_library_path(
            final_library_path(root, manga, chapter, self._naming()), root
        )
        recorded = (
            self._recorded_library_path(str(existing["library_path"]), root)
            if existing.get("library_path")
            else None
        )
        if existing.get("downloaded") and recorded is None:
            raise ExternalImportConflict(
                "Downloaded assembly has no recorded library path"
            )
        if destination.exists() and destination != recorded:
            raise ExternalImportConflict(
                "Another file already occupies the book destination"
            )
        paths = [recorded] if recorded is not None and recorded.exists() else []
        if paths and sha256(paths[0]) != existing.get("library_sha256"):
            raise ExternalImportConflict(
                "The assembled book differs from its hash ledger"
            )
        self._assert_library_paths_not_shared(
            manga_id, {chapter_id}, [destination, *paths]
        )
        self.database.assert_chapter_file_deletion_ready(manga_id, chapter_id)
        replacement = self._confined_library_path(
            destination.with_name(f"tankarr-replacement-{uuid.uuid4().hex}.cbz"), root
        )
        install_atomically(staged_cbz, replacement, expected_sha256=archive_sha256)
        # Even a missing old file gets a prepared receipt: an ambiguous SQLite
        # commit must never lead us to discard a replacement that did publish.
        quarantine = self._stage_library_files(
            paths or [destination], disposition="retain"
        )
        try:
            if any(
                sha256(staged) != existing.get("library_sha256")
                for _original, staged in quarantine.moved
            ):
                raise ExternalImportConflict(
                    "The assembled book changed before retirement"
                )
            with self.database.write_snapshot():
                current = self.database.get_chapter(chapter_id)
                if any(
                    current.get(key) != existing.get(key)
                    for key in (
                        "manga_id",
                        "volume",
                        "chapter",
                        "language",
                        "release_unit",
                        "provider",
                        "downloaded",
                        "library_path",
                        "library_sha256",
                        "local_import_sha256",
                        "assembled_from",
                    )
                ):
                    raise ExternalImportConflict(
                        "The assembled book changed before publication"
                    )
                with self._book_publication(manga_id, chapter):
                    self.database.publish_external_chapter(
                        manga_id, chapter, replacement, archive_sha256, content_sha256
                    )
                self.database.mark_deletion_replacement(
                    quarantine.operation_id, chapter_id, archive_sha256
                )
                with self.database.connect() as connection:
                    self.database._commit_deletion_operation(
                        connection, quarantine.operation_id
                    )
        except Exception as exc:
            self._handle_deletion_database_exception(quarantine, exc)
            # The prepared receipt was rolled back: the original book is back
            # and the replacement was never published in the database.
            if replacement.exists() and sha256(replacement) == archive_sha256:
                replacement.unlink()
                fsync_directory(replacement.parent)
            raise
        retirement = self._commit_file_quarantine(quarantine)
        self.assert_mutations_allowed()
        destination = self._organize_imported_chapter_locked(chapter_id, archive_sha256)
        return {
            "chapter": self.database.get_chapter(chapter_id),
            "path": str(destination),
            "reused": False,
            "_already_imported": False,
            "assembly_retirement": retirement,
        }

    def _adopt_matching_metadata_less_external_import(
        self,
        path: Path,
        manga: dict[str, Any],
        chapter: dict[str, Any],
        content_sha256: str,
    ) -> None:
        """Add ComicInfo to an exact hand-imported ZIP, never to other content.

        A user may copy a completed .cbr/.zip into the canonical library path
        before Tankarr publishes its normalized book.  The portable file then
        exists but has no ComicInfo and is intentionally absent from the DB.
        Compare the ordered page payload ledger first; only an exact match may
        be rewritten and adopted.  This preserves the no-overwrite boundary.
        """

        try:
            read_comic_info(path)
            return
        except ValueError as exc:
            if str(exc) != "CBZ has no ComicInfo.xml":
                raise
        try:
            actual_content_sha256 = self._local_cbz_content_sha256(path)
        except LocalImportConflict as exc:
            raise ExternalImportConflict(str(exc)) from exc
        if not hmac.compare_digest(actual_content_sha256, content_sha256):
            raise ExternalImportConflict(
                "Different content already exists at the canonical external import path"
            )
        pages = count_archive_pages(path)
        replace_comic_info(
            path,
            build_comic_info(manga, chapter, pages),
            allow_missing=True,
        )

    def _publish_local_import_locked(
        self,
        manga: dict[str, Any],
        chapter: dict[str, Any],
        staged_cbz: Path,
        archive_sha256: str,
        content_sha256: str,
        cover_source: Path | None,
    ) -> dict[str, Any]:
        self.assert_mutations_allowed()
        if not self._valid_sha256(archive_sha256) or not self._valid_sha256(
            content_sha256
        ):
            raise ValueError("Local import has an invalid SHA-256 ledger")
        current_manga = self.database.get_manga(str(manga["id"]))
        catalogue_local_target = current_manga.get("provider") == "catalogue" and (
            manga.get("provider") == "local"
            or manga.get("_local_import_target") is True
        )
        if current_manga.get("provider") not in {
            "local",
            "catalogue",
        } or local_series_identity(
            current_manga.get("source_title") or current_manga.get("title"),
            current_manga.get("authors", []),
        ) != local_series_identity(
            manga.get("source_title") or manga.get("title"),
            manga.get("authors", []),
        ):
            raise LocalImportConflict(
                "Local series changed or was deleted while the import was prepared"
            )

        release_identity = local_release_identity(
            chapter.get("language"), chapter.get("volume"), chapter.get("chapter")
        )
        matches: list[dict[str, Any]] = []
        for candidate in self.database.list_all_chapters(current_manga["id"]):
            if candidate.get("provider") != "local":
                continue
            try:
                candidate_identity = local_release_identity(
                    candidate.get("language"),
                    candidate.get("volume"),
                    candidate.get("chapter"),
                )
            except ValueError:
                continue
            if candidate_identity == release_identity:
                matches.append(candidate)
        if len(matches) > 1:
            identifiers = ", ".join(sorted(str(item["id"]) for item in matches))
            raise LocalImportConflict(
                "Multiple local chapters have the same language/volume/chapter "
                f"identity: {identifiers}. Resolve the duplicate records first."
            )

        imported_chapter = dict(chapter)
        existing = matches[0] if matches else None
        if existing is not None:
            imported_chapter["id"] = existing["id"]
        else:
            try:
                collision = self.database.get_chapter(str(imported_chapter["id"]))
            except KeyError:
                collision = None
            if collision is not None:
                raise LocalImportConflict(
                    "Deterministic local chapter ID collides with a different "
                    f"release: {collision['id']}"
                )

        stored_content_sha256 = (
            str(existing.get("local_import_sha256") or "") if existing else ""
        )
        if stored_content_sha256 and not self._valid_sha256(stored_content_sha256):
            raise LocalImportConflict(
                f"Local import ledger is invalid for chapter {imported_chapter['id']}"
            )
        if stored_content_sha256 and stored_content_sha256 != content_sha256:
            raise LocalImportConflict(
                "Different content already exists for local release "
                f"{self._local_release_label(imported_chapter)}"
            )

        # The importer owns this private staging path and validated it while
        # packaging. Atomic installation binds it to the immutable archive
        # ledger and verifies the durable destination after fsync.
        staged_info = {
            "page_count": int(imported_chapter.get("pages") or 0),
            "size": staged_cbz.stat().st_size,
            "sha256": archive_sha256,
        }

        root = self._series_root(current_manga)
        destination = self._confined_library_path(
            final_library_path(root, current_manga, imported_chapter, self._naming()),
            root,
        )
        self._assert_library_paths_not_shared(
            current_manga["id"], {str(imported_chapter["id"])}, [destination]
        )

        if existing is not None and existing.get("downloaded"):
            recorded_path = existing.get("library_path")
            if not recorded_path:
                raise LocalImportConflict(
                    f"Downloaded local chapter {existing['id']} has no library path"
                )
            recorded = self._recorded_library_path(str(recorded_path), root)
            if recorded.exists():
                archive_info = self._validate_matching_local_import(
                    recorded,
                    content_sha256,
                    stored_archive_sha256=existing.get("library_sha256"),
                    stored_content_sha256=stored_content_sha256 or None,
                )
                with self._book_publication(
                    current_manga["id"], imported_chapter, cover_source
                ):
                    self.database.publish_local_chapter(
                        current_manga["id"],
                        imported_chapter,
                        recorded,
                        archive_info["sha256"],
                        content_sha256,
                        allow_catalogue_series=catalogue_local_target,
                    )
                destination = self._organize_imported_chapter_locked(
                    str(imported_chapter["id"]), archive_info["sha256"]
                )
                cover_result = self._publish_local_cover_locked(
                    current_manga, imported_chapter["language"], cover_source
                )
                return {
                    "chapter": self.database.get_chapter(str(imported_chapter["id"])),
                    "path": str(destination),
                    "reused": True,
                    "_already_imported": True,
                    **cover_result,
                }
            if not stored_content_sha256:
                raise LocalImportConflict(
                    "Downloaded local chapter is missing and has no content ledger; "
                    "refusing an unverifiable replacement"
                )

        destination_preexisted = destination.exists()
        if destination_preexisted:
            published_info = self._validate_matching_local_import(
                destination,
                content_sha256,
                stored_content_sha256=stored_content_sha256 or None,
            )
        else:
            install_atomically(staged_cbz, destination, expected_sha256=archive_sha256)
            published_info = staged_info

        try:
            with self._book_publication(
                current_manga["id"], imported_chapter, cover_source
            ):
                self.database.publish_local_chapter(
                    current_manga["id"],
                    imported_chapter,
                    destination,
                    published_info["sha256"],
                    content_sha256,
                    allow_catalogue_series=catalogue_local_target,
                )
        except Exception as exc:
            if not destination_preexisted:
                try:
                    destination.unlink(missing_ok=True)
                    fsync_directory(destination.parent)
                except OSError as cleanup_error:
                    raise ImportDurabilityError(
                        "Local import database publication failed and the new CBZ "
                        f"could not be rolled back: {destination}: {cleanup_error}"
                    ) from exc
            raise

        cover_result = self._publish_local_cover_locked(
            current_manga, imported_chapter["language"], cover_source
        )
        return {
            "chapter": self.database.get_chapter(str(imported_chapter["id"])),
            "path": str(destination),
            "reused": bool(existing is not None or destination_preexisted),
            "_already_imported": False,
            **cover_result,
        }

    def _validate_matching_local_import(
        self,
        path: Path,
        content_sha256: str,
        *,
        stored_archive_sha256: object = None,
        stored_content_sha256: str | None = None,
    ) -> dict[str, Any]:
        if path.is_symlink() or not path.is_file():
            raise LocalImportConflict(f"Unsafe existing local import path: {path}")
        archive_info = validate_cbz(path)
        if stored_archive_sha256:
            expected_archive_sha256 = str(stored_archive_sha256)
            if not self._valid_sha256(expected_archive_sha256):
                raise LocalImportConflict(f"Invalid stored library hash for {path}")
            if archive_info["sha256"] != expected_archive_sha256:
                raise LocalImportConflict(
                    f"Existing local CBZ differs from its stored hash: {path}"
                )
        actual_content_sha256 = self._local_cbz_content_sha256(path)
        if stored_content_sha256 and actual_content_sha256 != stored_content_sha256:
            raise LocalImportConflict(
                f"Existing local CBZ differs from its content ledger: {path}"
            )
        if actual_content_sha256 != content_sha256:
            raise LocalImportConflict(
                "Different content already exists for the same local "
                f"language/volume/chapter: {path}"
            )
        return archive_info

    @staticmethod
    def _local_cbz_content_sha256(path: Path) -> str:
        digest = hashlib.sha256(LOCAL_CONTENT_FINGERPRINT_VERSION)
        with zipfile.ZipFile(path) as archive:
            entries = sorted(
                (
                    entry
                    for entry in archive.infolist()
                    if not entry.is_dir()
                    and Path(entry.filename).suffix.lower() in IMAGE_SUFFIXES
                ),
                key=lambda entry: entry.filename.casefold(),
            )
            if not entries:
                raise LocalImportConflict(f"Local CBZ has no image pages: {path}")
            for index, entry in enumerate(entries, start=1):
                with archive.open(entry) as handle:
                    _update_local_content_fingerprint(
                        digest,
                        index,
                        entry.file_size,
                        iter(lambda: handle.read(1024 * 1024), b""),
                    )
        return digest.hexdigest()

    def _publish_local_cover_locked(
        self,
        manga: dict[str, Any],
        language: str,
        cover_source: Path | None,
    ) -> dict[str, Any]:
        current = self.database.get_manga(str(manga["id"]))
        if current.get("cover_url") or cover_source is None:
            return {"cover_url": current.get("cover_url")}
        suffix = cover_source.suffix.lower()
        if suffix not in IMAGE_SUFFIXES or cover_source.is_symlink():
            return {
                "cover_url": None,
                "cover_error": "Prepared cover is not a supported regular image",
            }
        covers_dir = self.settings.data_dir / "covers" / str(manga["id"])
        destination = covers_dir / f"cover{suffix}"
        preexisted = destination.exists()
        try:
            install_atomically(cover_source, destination)
            updated = dict(current)
            updated["cover_url"] = f"/api/covers/local/{manga['id']}/{destination.name}"
            saved = self.database.upsert_manga(updated, language)
            return {"cover_url": saved.get("cover_url")}
        except Exception as exc:  # noqa: BLE001 - the chapter import remains valid
            if not preexisted:
                try:
                    destination.unlink(missing_ok=True)
                    if destination.parent.exists():
                        fsync_directory(destination.parent)
                except OSError:
                    pass
            return {
                "cover_url": current.get("cover_url"),
                "cover_error": f"{type(exc).__name__}: {exc}",
            }

    @staticmethod
    def _local_release_label(chapter: dict[str, Any]) -> str:
        volume = str(chapter.get("volume") or "-")
        number = str(chapter.get("chapter") or "-")
        language = str(chapter.get("language") or "-")
        return f"volume {volume}, chapter {number}, language {language}"

    async def refresh_metadata(self, manga_id: str) -> dict[str, Any]:
        self.assert_mutations_allowed()
        requested = self.database.get_manga(manga_id)
        if requested.get("provider") in NO_REMOTE_PROVIDERS:
            return requested
        provider = self.provider_for(requested.get("provider"))
        manga = await provider.get_manga(manga_id)
        async with self._mutation_lock:
            self.assert_mutations_allowed()
            # Removed meanwhile: KeyError, never a new row for a deleted series.
            current = self.database.get_manga(manga_id)
            if current.get("provider") != requested.get("provider"):
                return current
            manga["preferred_language"] = current["preferred_language"]
            self.database.upsert_manga(manga, current["preferred_language"])
            chapters = self.database.list_chapters(
                manga_id, current["preferred_language"]
            )
            allowed, reason = self._future_monitoring_capability(manga, chapters)
            return self.database.set_future_monitoring_capability(
                manga_id, allowed=allowed, reason=reason
            )

    async def rename_manga(self, manga_id: str, title: str) -> dict[str, Any]:
        """Persist a display-title override and reorganize owned library files."""

        normalized = " ".join(str(title or "").split())
        if not normalized:
            raise ValueError("Series title cannot be empty")
        if len(normalized) > 200:
            raise ValueError("Series title cannot exceed 200 characters")

        def rename() -> dict[str, Any]:
            self.assert_mutations_allowed()
            current = self.database.get_manga(manga_id)
            automatic_title = str(
                current.get("metadata_title") or current.get("source_title") or ""
            )
            next_override = None if normalized == automatic_title else normalized
            return self._apply_series_title_state_locked(
                current,
                metadata_title=current.get("metadata_title"),
                title_override=next_override,
                publish_metadata=True,
            )

        async with self._mutation_lock:
            return await self._finish_import_thread(rename)

    async def apply_metadata_title(
        self, manga_id: str, title: str | None
    ) -> dict[str, Any]:
        """Adopt one verified catalogue title without overriding user choice."""

        normalized = " ".join(str(title or "").split()) or None
        if normalized is not None and len(normalized) > 200:
            raise ValueError("Series title cannot exceed 200 characters")

        def apply() -> dict[str, Any]:
            self.assert_mutations_allowed()
            current = self.database.get_manga(manga_id)
            return self._apply_series_title_state_locked(
                current,
                metadata_title=normalized,
                title_override=current.get("title_override"),
                publish_metadata=False,
            )

        async with self._mutation_lock:
            return await self._finish_import_thread(apply)

    def _apply_series_title_state_locked(
        self,
        current: dict[str, Any],
        *,
        metadata_title: object,
        title_override: object,
        publish_metadata: bool,
    ) -> dict[str, Any]:
        manga_id = str(current["id"])
        previous_title = str(current["title"])
        previous_metadata_title = current.get("metadata_title")
        previous_override = current.get("title_override")
        next_metadata_title = str(metadata_title or "").strip() or None
        next_override = str(title_override or "").strip() or None
        next_title = str(
            next_override or next_metadata_title or current.get("source_title") or ""
        )
        state_changed = (
            next_metadata_title != previous_metadata_title
            or next_override != previous_override
        )
        if not state_changed:
            return self._series_title_result(current, previous_title, updated=False)

        if next_title == previous_title:
            updated = self.database.set_manga_title_state(
                manga_id,
                metadata_title=next_metadata_title,
                title_override=next_override,
            )
            return self._series_title_result(updated, previous_title, updated=True)

        root = self._series_root(current)
        renamed = dict(current)
        renamed["title"] = next_title
        file_pairs = self._series_rename_file_pairs(manga_id, renamed, root)
        source_parents = {source.parent for source, _ in file_pairs}
        for _, destination in file_pairs:
            if destination.parent not in source_parents and destination.parent.exists():
                raise FileExistsError(
                    "Refusing to merge a renamed series into an existing "
                    f"directory: {destination.parent}"
                )
        sidecar_pairs = self._series_rename_sidecar_pairs(file_pairs, root)
        previous_organization = self.last_library_organization

        self.database.set_manga_title_state(
            manga_id,
            metadata_title=next_metadata_title,
            title_override=next_override,
        )
        preview = self._organize_library_files(root, True, {manga_id})
        if preview.get("organization_blocked") or preview.get("deferred"):
            self.database.set_manga_title_state(
                manga_id,
                metadata_title=previous_metadata_title,
                title_override=previous_override,
            )
            self.last_library_organization = previous_organization
            raise SeriesRenameError(self._rename_failure_message(preview))

        organization = self._organize_library_files(root, False, {manga_id})
        if organization.get("organization_blocked") or organization.get("deferred"):
            rollback = self._rollback_series_title_state(
                manga_id,
                previous_metadata_title,
                previous_override,
                root,
            )
            if rollback.get("organization_blocked") or rollback.get("deferred"):
                self.last_library_organization = self._organization_report(
                    warnings=[
                        "Series rename failed and its automatic rollback is incomplete",
                        *list(rollback.get("warnings") or []),
                    ],
                    organization_blocked=True,
                )
                raise SeriesRenameError(
                    "Series rename failed and automatic path rollback is incomplete; "
                    "library mutations are now blocked"
                )
            self.last_library_organization = previous_organization
            raise SeriesRenameError(self._rename_failure_message(organization))

        moved_sidecars: list[tuple[Path, Path]] = []
        try:
            moved_sidecars = self._move_series_sidecars(sidecar_pairs)
        except Exception as exc:
            rollback = self._rollback_series_title_state(
                manga_id,
                previous_metadata_title,
                previous_override,
                root,
            )
            if rollback.get("organization_blocked") or rollback.get("deferred"):
                self.last_library_organization = self._organization_report(
                    warnings=[
                        "Series sidecar relocation failed and path rollback is incomplete",
                        *list(rollback.get("warnings") or []),
                    ],
                    organization_blocked=True,
                )
            else:
                self.last_library_organization = previous_organization
            raise SeriesRenameError(
                f"Unable to relocate series artwork: {type(exc).__name__}: {exc}"
            ) from exc

        old_parents = {source.parent for source, _ in sidecar_pairs}
        old_parents.update(source.parent for source, _ in file_pairs)
        cleanup_warnings: list[str] = []
        try:
            directories_removed = self._remove_empty_directories(old_parents, root)
        except (OSError, UnsafeLibraryPath) as exc:
            directories_removed = 0
            cleanup_warnings.append(
                f"Unable to remove an empty old series directory: {exc}"
            )
        organization["directories_removed"] = (
            int(organization.get("directories_removed") or 0) + directories_removed
        )
        organization["scan_required"] = bool(
            organization.get("scan_required") or moved_sidecars
        )
        self.last_library_organization = organization

        metadata_result = None
        if publish_metadata:
            try:
                metadata_result = self._publish_metadata_to_library_locked(manga_id)
            except Exception as exc:  # noqa: BLE001 - the rename already committed
                metadata_result = {
                    "reader_independent": True,
                    "checked": 0,
                    "updated": 0,
                    "errors": [{"error": f"{type(exc).__name__}: {exc}"[:500]}],
                }
        warnings = cleanup_warnings + [
            str(item.get("error") or "Metadata publication failed")
            for item in (metadata_result or {}).get("errors") or []
        ]
        updated = self.database.get_manga(manga_id)
        return self._series_title_result(
            updated,
            previous_title,
            updated=True,
            sidecars_moved=len(moved_sidecars),
            organization=organization,
            metadata=metadata_result,
            warnings=warnings,
        )

    def _rollback_series_title_state(
        self,
        manga_id: str,
        previous_metadata_title: object,
        previous_override: object,
        root: Path,
    ) -> dict[str, Any]:
        self.database.set_manga_title_state(
            manga_id,
            metadata_title=(
                str(previous_metadata_title)
                if previous_metadata_title is not None
                else None
            ),
            title_override=(
                str(previous_override) if previous_override is not None else None
            ),
        )
        return self._organize_library_files(root, False, {manga_id})

    def _series_title_result(
        self,
        manga: dict[str, Any],
        previous_title: str,
        *,
        updated: bool,
        sidecars_moved: int = 0,
        organization: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "updated": updated,
            "manga": manga,
            "previous_title": previous_title,
            "title": manga["title"],
            "sidecars_moved": sidecars_moved,
            "organization": organization or self._organization_report(),
            "metadata": metadata,
            "warnings": warnings or [],
        }

    @staticmethod
    def _rename_failure_message(report: dict[str, Any]) -> str:
        warnings = [str(item) for item in report.get("warnings") or [] if item]
        if warnings:
            return warnings[0]
        if report.get("deferred"):
            return "Series rename is waiting for active downloads to finish"
        return "Series rename could not be completed safely"

    def _series_rename_file_pairs(
        self,
        manga_id: str,
        renamed: dict[str, Any],
        root: Path,
    ) -> list[tuple[Path, Path]]:
        pairs: list[tuple[Path, Path]] = []
        for chapter in self.database.list_all_chapters(manga_id):
            recorded = chapter.get("library_path")
            if not chapter.get("downloaded") or not recorded:
                continue
            source = self._recorded_library_path(str(recorded), root)
            destination = self._confined_library_path(
                final_library_path(root, renamed, chapter, self._naming()), root
            )
            if source != destination:
                pairs.append((source, destination))
        return pairs

    def _library_sidecar_pairs(
        self, file_pairs: list[tuple[Path, Path]], roots: set[Path]
    ) -> list[tuple[Path, Path]]:
        return [
            pair
            for root in sorted(roots)
            for pair in self._series_rename_sidecar_pairs(
                [item for item in file_pairs if item[0].is_relative_to(root)], root
            )
        ]

    def _series_rename_sidecar_pairs(
        self,
        file_pairs: list[tuple[Path, Path]],
        root: Path,
    ) -> list[tuple[Path, Path]]:
        candidates: dict[Path, Path] = {}
        for source, destination in file_pairs:
            for suffix in sorted(MANAGED_ARTWORK_SUFFIXES):
                source_sidecar = self._confined_artwork_sidecar(
                    source.with_suffix(suffix), root
                )
                destination_sidecar = self._confined_artwork_sidecar(
                    destination.with_suffix(suffix), root
                )
                if source_sidecar.exists() and source_sidecar != destination_sidecar:
                    candidates[source_sidecar] = destination_sidecar
            for suffix in sorted(MANAGED_ARTWORK_SUFFIXES):
                source_cover = self._confined_artwork_sidecar(
                    source.parent / f"cover{suffix}", root
                )
                destination_cover = self._confined_artwork_sidecar(
                    destination.parent / f"cover{suffix}", root
                )
                if source_cover.exists() and source_cover != destination_cover:
                    candidates[source_cover] = destination_cover

        pairs = sorted(candidates.items(), key=lambda item: str(item[0]))
        targets: dict[Path, Path] = {}
        for source, destination in pairs:
            if destination in targets:
                raise FileExistsError(
                    f"Artwork {targets[destination]} and {source} would both "
                    f"move to {destination}"
                )
            targets[destination] = source
        self._preflight_library_file_deletions([source for source, _ in pairs], root)
        for source, destination in pairs:
            if source.is_symlink() or not source.is_file():
                raise UnsafeLibraryPath(f"Unsafe artwork sidecar: {source}")
            if destination.exists():
                raise FileExistsError(
                    f"Refusing to overwrite series artwork: {destination}"
                )
        return pairs

    def _move_series_sidecars(
        self, pairs: list[tuple[Path, Path]]
    ) -> list[tuple[Path, Path]]:
        moved: list[tuple[Path, Path]] = []
        try:
            for source, destination in pairs:
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    raise FileExistsError(
                        f"Series artwork destination appeared: {destination}"
                    )
                source.rename(destination)
                moved.append((source, destination))
            self._fsync_directories({path.parent for pair in moved for path in pair})
            return moved
        except Exception:
            for source, destination in reversed(moved):
                if destination.exists() and not source.exists():
                    source.parent.mkdir(parents=True, exist_ok=True)
                    destination.rename(source)
            self._fsync_directories({path.parent for pair in moved for path in pair})
            raise

    async def refresh_manga(self, manga_id: str, language: str | None = None) -> dict:
        while True:
            self.assert_mutations_allowed()
            requested = self.database.get_manga(manga_id)
            source = requested.get("provider")
            selected_language = language or requested["preferred_language"]
            remote: dict[str, Any] = {}
            chapters: list[dict[str, Any]] = []
            if source not in NO_REMOTE_PROVIDERS:
                # The source answers before the lock is taken: a slow one must
                # not hold up imports, deletions and every other change.
                provider = self.provider_for(source)
                try:
                    remote = await provider.get_manga(manga_id)
                    chapters = await provider.list_chapters(manga_id, selected_language)
                except Exception as exc:
                    exc.add_note(PRIMARY_SOURCE_FAILURE_NOTE)
                    with suppress(KeyError):  # the series was removed meanwhile
                        self.database.record_primary_source_result(
                            manga_id, error=f"{type(exc).__name__}: {exc}"
                        )
                    raise
            async with self._mutation_lock:
                self.assert_mutations_allowed()
                # Removed meanwhile: KeyError, never a new row for a deleted series.
                current = self.database.get_manga(manga_id)
                if all(
                    current.get(key) == requested.get(key)
                    for key in ("provider", "preferred_language")
                ):
                    return await self._apply_refresh_locked(
                        current, remote, chapters, selected_language
                    )
            # The operator chose another source or language while this one
            # answered. That choice wins: ask again, for it.
            language = None

    async def _apply_refresh_locked(
        self,
        current: dict[str, Any],
        remote: dict[str, Any],
        chapters: list[dict[str, Any]],
        selected_language: str,
    ) -> dict:
        """Record what the primary source answered; the caller holds the lock."""

        manga_id = str(current["id"])
        if current.get("provider") in NO_REMOTE_PROVIDERS:
            # Local and catalogue series have no primary remote: their
            # chapters come from mapped release sources only. Those rows
            # still need their unit settled, and they are the ones that
            # need it most: a source publishing whole tankobon through a
            # chapter-shaped API (XCOMIC's "Volume 1", 299 pages) leaves a
            # book filed as a chapter with no number, which the queue
            # refuses for ever. Leaving early skipped that for every
            # catalogue series - which is nearly all of them.
            reclassified = await self._reconcile_release_units(manga_id)
            return {
                "manga_id": manga_id,
                "language": current["preferred_language"],
                "monitor_mode_before": current["monitor_mode"],
                "monitor_mode": current["monitor_mode"],
                "future_monitoring_allowed": False,
                "future_monitoring_reason": "No download source linked yet",
                "seen": 0,
                "new_chapter_ids": [],
                "reclassified_providers": reclassified,
            }
        remote["preferred_language"] = selected_language
        self.database.upsert_manga(remote, selected_language)
        self.database.record_primary_source_result(manga_id)
        mode_before = current["monitor_mode"]
        result = await self._finish_import_thread(
            lambda: self.database.upsert_chapters(
                manga_id,
                chapters,
                monitor_new=mode_before in FUTURE_MONITOR_MODES,
            )
        )
        reclassified = await self._reconcile_release_units(manga_id)
        if reclassified:
            result = {**result, "reclassified_providers": reclassified}
        allowed, reason = self._future_monitoring_capability(remote, chapters)
        mode_after = mode_before if allowed else terminal_monitor_mode(mode_before)
        self.database.set_future_monitoring_capability(
            manga_id,
            allowed=allowed,
            reason=reason,
            monitor_mode=mode_after if mode_after != mode_before else None,
        )
        return {
            "manga_id": manga_id,
            "language": selected_language,
            "monitor_mode_before": mode_before,
            "monitor_mode": mode_after,
            "future_monitoring_allowed": allowed,
            "future_monitoring_reason": reason,
            **result,
        }

    async def create_manual_download_job(
        self,
        chapter_id: str,
        *,
        replace: bool = False,
        supersedes: str | None = None,
        quality_override: bool = False,
        origin: str = "manual",
    ) -> dict[str, Any]:
        """Queue one release by hand, or an automatic upgrade.

        ``replace`` (or an explicit ``supersedes``) names the file already in
        the library for the same logical chapter; it moves to the recycle bin
        only after this download has itself passed every gate, never before.
        Measured live: deleting first and refusing the replacement cost a
        chapter. ``quality_override`` waives the length gate for this job.
        ``origin="upgrade"`` marks a job no person asked for: re-ranking may
        change or cancel it, and it never clears a block.
        """

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            chapter = self.database.get_chapter(chapter_id)
            manga = self.database.get_manga(chapter["manga_id"])
            if chapter["language"] != manga["preferred_language"]:
                raise ValueError(
                    "Chapter language no longer matches the manga language profile"
                )
            if chapter["downloaded"]:
                raise ValueError("Chapter already downloaded")
            if replace and supersedes is None:
                from tankarr.series_unit import is_volume_release

                siblings = self.database.list_chapters(
                    manga["id"], manga["preferred_language"]
                )
                volume_scoped = volume_scoped_numbering(siblings)
                wanted = (
                    ("volume", canonical_number(chapter.get("volume")))
                    if is_volume_release(chapter)
                    else logical_release_key(chapter, volume_scoped=volume_scoped)
                )
                for sibling in siblings:
                    if not sibling.get("downloaded"):
                        continue
                    key = (
                        ("volume", canonical_number(sibling.get("volume")))
                        if is_volume_release(sibling)
                        else logical_release_key(sibling, volume_scoped=volume_scoped)
                    )
                    if key == wanted:
                        supersedes = str(sibling["id"])
                        break
            manual = origin == "manual"
            if not manual:
                # An older upgrade of this slot follows the ranking first, so
                # the slot never holds two jobs.
                self._rerank_queued_jobs_locked(str(manga["id"]))
            else:
                # An explicit retry is the operator's answer to a failed release:
                # it clears the block that keeps automation away from it.
                self.database.unblock_release(str(chapter["id"]))
            job = self.database.create_job(
                manga["id"],
                chapter["id"],
                manga["preferred_language"],
                force=manual,
                origin=origin,
            )
            if supersedes or quality_override:
                job = self.database.annotate_job(
                    int(job["id"]),
                    supersedes=(
                        supersedes
                        if supersedes and supersedes != str(chapter["id"])
                        else None
                    ),
                    quality_override=quality_override or None,
                )
            return job

    # One audit pass measures at most this many library files. The whole
    # sweep costs a header read per page from the library storage, so it is
    # spread over maintenance cycles instead of stalling one.
    QUALITY_AUDIT_PER_PASS = 800
    # Where the unrestricted sweep resumes next pass: without it, every pass
    # re-walked the library alphabetically from the top, so a few large
    # early-alphabet series (or, once those cleared, whichever came right
    # after) always spent the whole budget before reaching the rest, and
    # late-alphabet series went unmeasured for the library's entire life.
    QUALITY_AUDIT_CURSOR_SETTING = "__runtime_quality_audit_cursor"

    def _settle_degraded_download(
        self,
        job: dict[str, Any],
        manga: dict[str, Any],
        chapter: dict[str, Any],
        quality: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Decide a length refusal: waived, corroborated, or recorded and kept.

        Shape, black-card and resolution refusals are never waived. An
        unknown refusal is also kept: only a measured length shortfall is
        waived when the operator said "download anyway",
        or when another source's copy of the same chapter measures the same
        - two sources agreeing is the chapter being short, not two fragments.
        A refusal that stands is recorded with its measurement, so the next
        source's copy can be compared with it.
        """

        manga_id = str(manga["id"])
        chapter_id = str(chapter["id"])
        if quality.get("refusal_kind") != "length":
            self.database.record_page_quality(
                manga_id, chapter_id, verdict=page_quality.REFUSED, assessment=quality
            )
            return None
        if bool(job.get("quality_override")):
            return {
                **quality,
                "verdict": page_quality.OK,
                "reason": "short for this series; accepted by the operator (download anyway)",
            }
        witness = self._length_corroborated(manga_id, chapter, quality)
        if witness is not None:
            return {
                **quality,
                "verdict": page_quality.OK,
                "reason": f"short for this series; {witness} carries the same length",
            }
        self.database.record_page_quality(
            manga_id, chapter_id, verdict=page_quality.REFUSED, assessment=quality
        )
        return None

    def _length_corroborated(
        self, manga_id: str, chapter: dict[str, Any], quality: dict[str, Any]
    ) -> str | None:
        """The other source whose copy of this chapter has the same length."""

        if quality.get("refusal_kind") != "length":
            return None
        height = float(quality.get("normalized_height") or 0)
        if height <= 0:
            return None
        measured = self.database.page_quality(manga_id)

        def source_of(release: dict[str, Any]) -> str:
            # The named source, not the aggregator: two Suwayomi extensions
            # are two sources, and a witness must be another one.
            return str(release.get("source_name") or _release_source_key(release))

        own_source = source_of(chapter)
        try:
            siblings = self.database.slot_release_ids(manga_id, str(chapter["id"]))
        except KeyError:
            return None
        for sibling_id in siblings:
            if sibling_id == str(chapter["id"]):
                continue
            record = measured.get(sibling_id)
            if not record:
                continue
            # A matching height alone does not prove a sound copy. Unknown
            # historical refusals and non-length failures cannot corroborate.
            if record.get("verdict") != page_quality.OK and not (
                record.get("verdict") in (page_quality.DEGRADED, page_quality.REFUSED)
                and record.get("refusal_kind") == "length"
            ):
                continue
            try:
                sibling = self.database.get_chapter(sibling_id)
            except KeyError:
                continue
            if source_of(sibling) == own_source:
                continue
            other = float(record.get("normalized_height") or 0)
            if other <= 0:
                continue
            if (
                abs(other - height) / max(other, height)
                <= page_quality.CORROBORATION_TOLERANCE
            ):
                return str(
                    sibling.get("source_name")
                    or sibling.get("provider")
                    or "another source"
                )
        return None

    def _assess_downloaded_pages(
        self, manga_id: str, pages: list[Path], chapter: object = None
    ) -> dict[str, Any]:
        """Compare freshly downloaded pages with this series' own chapters."""

        measurement = page_quality.measure_pages(pages)
        return page_quality.assess(
            measurement,
            self._page_quality_baseline(manga_id),
            compare_length=page_quality.is_measurable(chapter),
        )

    def _chapter_numbers(self, manga_id: str) -> dict[str, object]:
        manga = self.database.get_manga(manga_id)
        return {
            str(release["id"]): release.get("chapter")
            for release in self.database.list_chapters(
                manga_id, str(manga["preferred_language"])
            )
        }

    def _page_quality_baseline(
        self,
        manga_id: str,
        measured: dict[str, Any] | None = None,
        numbers: dict[str, object] | None = None,
    ) -> dict[str, Any] | None:
        """The shape of this series' whole chapters, extras excluded.

        Extras are left out of the baseline as well as out of the judgement:
        a series with a run of two-page omake would otherwise talk its own
        floor down until nothing could ever be too short.
        """

        measured = (
            self.database.page_quality(manga_id) if measured is None else measured
        )
        numbers = self._chapter_numbers(manga_id) if numbers is None else numbers
        return page_quality.baseline_from(
            record
            for chapter_id, record in measured.items()
            if page_quality.is_measurable(numbers.get(chapter_id))
            and str(record.get("verdict")) != page_quality.REFUSED
        )

    async def audit_library_page_quality(
        self, *, limit: int | None = None, manga_ids: Iterable[str] | None = None
    ) -> dict[str, Any]:
        """Measure imported chapters, and report the ones that carry too little.

        The gate at download time can only judge a chapter against chapters it
        has already measured, so a library that predates it has no baseline at
        all. This walks it, newest measurement gaps first, and builds one.

        It never deletes and never re-queues on its own: it records a verdict.
        Acting on a verdict is ``recover_degraded_chapters``' decision, and
        only when another source can actually be asked for the chapter.

        ``manga_ids`` restricts the walk to named series and ignores the
        resume cursor below - crosses the whole library a few hundred files
        at a time, so a series near the end of it is days away; an operator
        looking at one unreadable chapter needs an answer about that series
        now.

        The unrestricted walk resumes after wherever the previous pass left
        off (``QUALITY_AUDIT_CURSOR_SETTING``) instead of always starting
        from the top of the alphabet, so a library too big for one pass
        still reaches every series within a bounded number of passes.
        """

        wanted_ids = {str(item) for item in manga_ids} if manga_ids else None
        measured = 0
        degraded: list[dict[str, Any]] = []
        budget = int(limit or self.QUALITY_AUDIT_PER_PASS)
        try:
            folder_of = self._series_folders()
        except LibraryUnavailable:
            return {"measured": 0, "degraded": [], "library_unavailable": True}
        manga_list = self.database.list_manga()
        if wanted_ids is None:
            manga_list = self._rotate_from_quality_audit_cursor(manga_list)
        last_visited: str | None = None
        for manga in manga_list:
            if measured >= budget:
                break
            manga_id = str(manga["id"])
            if wanted_ids is not None and manga_id not in wanted_ids:
                continue
            last_visited = manga_id
            root = folder_of(manga_id)
            if root is None:
                continue
            known = self.database.page_quality(manga_id)
            releases = [
                release
                for release in self.database.list_chapters(
                    manga_id, str(manga["preferred_language"])
                )
                if release.get("downloaded") and release.get("library_path")
            ]
            stale = [
                release
                for release in releases
                if str(release["id"]) not in known
                or (
                    known[str(release["id"])].get("library_sha256")
                    not in {"", str(release.get("library_sha256") or "")}
                )
            ]
            for release in stale:
                if measured >= budget:
                    break
                try:
                    path = self._recorded_library_path(
                        str(release["library_path"]), root
                    )
                except (UnsafeLibraryPath, ValueError):
                    continue
                if not path.exists():
                    continue
                try:
                    measurement = await asyncio.to_thread(
                        page_quality.measure_archive, path
                    )
                except (OSError, zipfile.BadZipFile):
                    continue
                measured += 1
                self.database.record_page_quality(
                    manga_id,
                    str(release["id"]),
                    verdict=page_quality.UNKNOWN,
                    assessment={**measurement, "reason": "measured by the audit"},
                    library_sha256=str(release.get("library_sha256") or ""),
                )
            # The verdict is only meaningful once the series has a baseline,
            # so it is decided in a second pass over everything measured -
            # including the rows this pass just wrote.
            known = self.database.page_quality(manga_id)
            numbers = {
                str(release["id"]): release.get("chapter") for release in releases
            }
            baseline = self._page_quality_baseline(manga_id, known, numbers)
            if baseline is None:
                continue
            # The parts of a split chapter are judged together, below.
            groups = page_quality.split_part_groups(releases)
            in_group = {str(part["id"]) for parts in groups.values() for part in parts}
            on_disk = {str(release["id"]) for release in releases}
            for chapter_id, record in known.items():
                if chapter_id in in_group:
                    continue
                if chapter_id not in on_disk:
                    continue  # a refused download, or a file since replaced
                # An extra has no expected length, but a page too tall to fit
                # a screen is unreadable whatever the chapter is, so it is
                # still judged on shape.
                verdict = page_quality.assess(
                    record,
                    baseline,
                    compare_length=page_quality.is_measurable(numbers.get(chapter_id)),
                )
                if verdict["verdict"] == str(record.get("verdict") or ""):
                    continue
                self.database.record_page_quality(
                    manga_id,
                    chapter_id,
                    verdict=str(verdict["verdict"]),
                    assessment=verdict,
                    library_sha256=str(record.get("library_sha256") or ""),
                )
                if verdict["verdict"] == page_quality.DEGRADED:
                    degraded.append(
                        {
                            "manga_id": manga_id,
                            "title": manga.get("title"),
                            "chapter_id": chapter_id,
                            "reason": verdict["reason"],
                        }
                    )
            degraded.extend(
                await self._judge_split_parts(manga, groups, known, baseline, releases)
            )
        if wanted_ids is None and last_visited is not None:
            self.database.save_setting(self.QUALITY_AUDIT_CURSOR_SETTING, last_visited)
        return {"measured": measured, "degraded": degraded}

    def _rotate_from_quality_audit_cursor(
        self, manga_list: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Start the walk after the series the previous pass last visited.

        Wraps to the beginning once the cursor is at or past the end, so the
        walk is a ring: every series comes up again eventually, and none is
        favoured just for sorting first.
        """

        cursor = self.database.get_setting_overrides().get(
            self.QUALITY_AUDIT_CURSOR_SETTING
        )
        if not cursor:
            return manga_list
        ids = [str(item["id"]) for item in manga_list]
        try:
            index = ids.index(cursor)
        except ValueError:
            return manga_list
        return manga_list[index + 1 :] + manga_list[: index + 1]

    async def _judge_split_parts(
        self,
        manga: dict[str, Any],
        groups: dict[str, list[dict[str, Any]]],
        known: dict[str, dict[str, Any]],
        baseline: dict[str, Any],
        releases: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Read the parts of each split chapter as one archive and judge that.

        A split whose parts add up to a chapter is a valid split and is kept.
        One that does not is a fragment however many files it comes in: every
        part is marked with the chapter it belongs to, so the recovery asks
        another source for the whole chapter and, once that is on disk, the
        parts Tankarr itself condemned are retired.
        """

        manga_id = str(manga["id"])
        degraded: list[dict[str, Any]] = []
        root = self._series_root(manga)
        wholes_on_disk = {
            canonical_number(release.get("chapter"))
            for release in releases
            if release.get("downloaded")
            and page_quality.is_measurable(release.get("chapter"))
            # Parts go only for a whole that opens and was not judged short.
            and self._book_opens(release.get("library_path"), root)
            and str((known.get(str(release["id"])) or {}).get("verdict"))
            != page_quality.DEGRADED
        }
        for whole, parts in groups.items():
            records = [known.get(str(part["id"])) for part in parts]
            if any(record is None for record in records):
                continue  # not every part is measured yet
            if whole in wholes_on_disk:
                condemned = [
                    str(part["id"])
                    for part, record in zip(parts, records, strict=True)
                    if str((record or {}).get("whole_chapter") or "") == whole
                ]
                if len(condemned) != len(parts):
                    # The whole chapter is in and these parts were never
                    # condemned: they are surplus, not a problem, and must
                    # not sit at "unknown" forever.
                    for part, record in zip(parts, records, strict=True):
                        assert record is not None
                        reason = (
                            f"chapter {whole} is on disk whole; this part is surplus"
                        )
                        if str(record.get("verdict")) == page_quality.OK and (
                            str(record.get("reason") or "") == reason
                        ):
                            continue
                        self.database.record_page_quality(
                            manga_id,
                            str(part["id"]),
                            verdict=page_quality.OK,
                            assessment={
                                **record,
                                "reason": reason,
                                "whole_chapter": "",
                            },
                            library_sha256=str(record.get("library_sha256") or ""),
                        )
                    continue
                if len(condemned) == len(parts):
                    try:
                        await self.delete_chapter_files(
                            manga_id,
                            condemned,
                            recycle=self.settings.retire_recycle,
                        )
                    except Exception as exc:  # noqa: BLE001 - next pass retries
                        logger.info(
                            "Could not retire the parts of chapter %s of %s: %s",
                            whole,
                            manga.get("title"),
                            exc,
                        )
                        continue
                    self.database.forget_page_quality(condemned)
                    logger.info(
                        "Retired %s parts of chapter %s of %s: the whole chapter is in",
                        len(condemned),
                        whole,
                        manga.get("title"),
                    )
                continue
            verdict = page_quality.assess(
                page_quality.combine([record for record in records if record]),
                baseline,
                compare_length=True,
            )
            short = verdict["verdict"] == page_quality.DEGRADED
            total = len(parts)
            for index, (part, record) in enumerate(zip(parts, records, strict=True), 1):
                assert record is not None
                if short:
                    reason = (
                        f"part {index}/{total} of chapter {whole}: "
                        f"together the parts still fall short ({verdict['reason']})"
                    )
                else:
                    reason = (
                        f"part {index}/{total} of chapter {whole}; "
                        "together the parts carry the whole chapter"
                    )
                new_verdict = page_quality.DEGRADED if short else page_quality.OK
                if new_verdict == str(record.get("verdict") or "") and reason == str(
                    record.get("reason") or ""
                ):
                    continue
                self.database.record_page_quality(
                    manga_id,
                    str(part["id"]),
                    verdict=new_verdict,
                    assessment={
                        **record,
                        "reason": reason,
                        "whole_chapter": whole if short else "",
                    },
                    library_sha256=str(record.get("library_sha256") or ""),
                )
                if short:
                    degraded.append(
                        {
                            "manga_id": manga_id,
                            "title": manga.get("title"),
                            "chapter_id": str(part["id"]),
                            "reason": reason,
                        }
                    )
        return degraded

    async def recover_degraded_chapters(
        self, manga_id: str, *, limit: int = 25
    ) -> dict[str, Any]:
        """Replace unreadable imports with the same chapter from another source.

        Blocking the degraded release first is what makes this converge: the
        ranking then has to choose something else, and a source that keeps
        serving fragments stops being asked for this work at all. When no
        other source carries the chapter there is nothing to replace it with,
        and an unreadable file still beats a hole, so it is kept and left
        visible with its verdict.
        """

        requeued: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        degraded = self.degraded_chapters(manga_id)
        wholes_handled: set[str] = set()
        for record in degraded[:limit]:
            chapter_id = str(record["chapter_id"])
            try:
                chapter = self.database.get_chapter(chapter_id)
            except KeyError:
                self.database.forget_page_quality([chapter_id])
                continue
            if not chapter.get("downloaded"):
                continue
            whole = str(record.get("whole_chapter") or "")
            if whole:
                # Split parts are one problem with one answer: the whole
                # chapter from a source that did not cut it.
                if whole in wholes_handled:
                    continue
                wholes_handled.add(whole)
                outcome = await self._replace_split_parts(
                    manga_id,
                    whole,
                    [
                        item
                        for item in degraded
                        if str(item.get("whole_chapter") or "") == whole
                    ],
                )
                (requeued if outcome.get("job_id") else kept).append(outcome)
                continue
            self.database.block_release(
                chapter_id, reason=f"Unreadable pages: {record.get('reason') or ''}"
            )
            self.database.record_source_failure(
                manga_id,
                _release_source_key(chapter),
                reason="served far less page than the work's chapters carry",
            )
            alternative = self._best_replacement_for(manga_id, chapter_id)
            if alternative is None:
                self.database.unblock_release(chapter_id)
                kept.append(
                    {
                        "chapter_id": chapter_id,
                        "chapter": chapter.get("chapter"),
                        "reason": "no other source carries this chapter",
                    }
                )
                continue
            try:
                # The degraded file stays until its replacement has passed
                # every gate: the worker deletes it at publish time, not now.
                job = await self.create_manual_download_job(
                    str(alternative["id"]), supersedes=chapter_id
                )
            except Exception as exc:  # noqa: BLE001 - the next pass retries
                logger.info(
                    "Could not replace degraded chapter %s: %s", chapter_id, exc
                )
                continue
            requeued.append(
                {
                    "chapter_id": chapter_id,
                    "chapter": chapter.get("chapter"),
                    "replacement": str(alternative["id"]),
                    "source": alternative.get("source_name")
                    or alternative.get("provider"),
                    "job_id": job.get("id"),
                }
            )
        return {"requeued": requeued, "kept": kept}

    async def _replace_split_parts(
        self, manga_id: str, whole: str, parts: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Queue the whole chapter for a set of fragments that never add up."""

        manga = self.database.get_manga(manga_id)
        part_ids = [str(item["chapter_id"]) for item in parts]
        chapters = []
        for part_id in part_ids:
            try:
                chapters.append(self.database.get_chapter(part_id))
            except KeyError:
                continue
        cut_by = {_release_source_key(chapter) for chapter in chapters}
        blocked = self.database.blocked_releases(manga_id)
        candidates = [
            release
            for release in self.database.list_chapters(
                manga_id, str(manga["preferred_language"])
            )
            if canonical_number(release.get("chapter")) == whole
            and not release.get("downloaded")
            and release.get("monitored")
            and str(release["id"]) not in blocked
            and _release_source_key(release) not in cut_by
        ]
        alternative = self._rank_replacement(manga_id, manga, candidates)
        label = f"{whole} ({len(part_ids)} parts)"
        if alternative is None:
            return {
                "chapter_id": part_ids[0] if part_ids else "",
                "chapter": label,
                "reason": "no other source carries the whole chapter",
            }
        for chapter in chapters:
            self.database.block_release(
                str(chapter["id"]),
                reason=f"Unreadable pages: fragment of chapter {whole}",
            )
            self.database.record_source_failure(
                manga_id,
                _release_source_key(chapter),
                reason="served a chapter in parts that do not add up to it",
            )
        try:
            job = await self.create_manual_download_job(str(alternative["id"]))
        except Exception as exc:  # noqa: BLE001 - the next pass retries
            logger.info("Could not queue whole chapter %s: %s", whole, exc)
            return {
                "chapter_id": part_ids[0] if part_ids else "",
                "chapter": label,
                "reason": f"could not queue the whole chapter: {exc}"[:200],
            }
        return {
            "chapter_id": part_ids[0] if part_ids else "",
            "chapter": label,
            "replacement": str(alternative["id"]),
            "source": alternative.get("source_name") or alternative.get("provider"),
            "job_id": job.get("id"),
        }

    def _rank_replacement(
        self,
        manga_id: str,
        manga: dict[str, Any],
        candidates: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        metadata_row = self.database.get_series_metadata(manga_id)
        metadata = (metadata_row or {}).get("data") or {}
        hosts = official_hosts(
            metadata.get("official_links"),
            language=str(manga.get("preferred_language") or ""),
        )
        ranking = self.database.ranking_for(manga)
        refused = ranking.refusals(candidates, hosts)
        candidates = [item for item in candidates if str(item["id"]) not in refused]
        if not candidates:
            return None
        demoted = (
            self.database.demoted_sources(manga_id)
            | self.database.global_demoted_sources()
        )
        return ranking.best(
            candidates,
            preferred_source=manga.get("preferred_source_key"),
            official_hosts=hosts,
            demoted_sources=demoted,
            health=self.database.source_health_components(),
        )

    def _best_replacement_for(
        self, manga_id: str, chapter_id: str
    ) -> dict[str, Any] | None:
        """The best other release of the same slot, ranked as anything else.

        ``preferred_download_candidates`` cannot answer this: a slot holding a
        downloaded file is satisfied by definition, so it returns nothing for
        exactly the slots that need replacing. The ranking itself has no such
        assumption, so the siblings go straight to it.
        """

        manga = self.database.get_manga(manga_id)
        metadata_row = self.database.get_series_metadata(manga_id)
        metadata = (metadata_row or {}).get("data") or {}
        hosts = official_hosts(
            metadata.get("official_links"),
            language=str(manga.get("preferred_language") or ""),
        )
        blocked = self.database.blocked_releases(manga_id)
        demoted = (
            self.database.demoted_sources(manga_id)
            | self.database.global_demoted_sources()
        )
        by_id = {
            str(release["id"]): release
            for release in self.database.list_chapters(
                manga_id, str(manga["preferred_language"])
            )
        }
        ranking = self.database.ranking_for(manga)
        blocked |= ranking.refusals(by_id.values(), hosts)
        siblings = [
            release
            for release_id in self.database.slot_release_ids(manga_id, chapter_id)
            if release_id != chapter_id
            and release_id not in blocked
            and (release := by_id.get(release_id)) is not None
            and not release.get("downloaded")
            and release.get("monitored")
        ]
        if not siblings:
            return None
        return ranking.best(
            siblings,
            preferred_source=manga.get("preferred_source_key"),
            official_hosts=hosts,
            demoted_sources=demoted,
            health=self.database.source_health_components(),
        )

    def degraded_chapters(self, manga_id: str) -> list[dict[str, Any]]:
        """Imported chapters this series' own shape says are unreadable."""

        measured = self.database.page_quality(manga_id)
        return [
            record
            for record in measured.values()
            if str(record.get("verdict")) == page_quality.DEGRADED
        ]

    def apply_unit_strategy(self, manga_id: str) -> dict[str, Any]:
        """Follow volumes when that is the edition the sources can finish.

        Whole-book titles stored as chapters are reclassified either way.
        The unit changes, and undownloaded chapters are unmonitored, only
        when ``auto_unit_strategy`` is on and the evidence is strong enough.
        Downloaded chapter files are not deleted.
        """

        from tankarr.unit_strategy import (
            decide_unit_strategy,
            whole_book_reclassifications,
        )

        self.assert_mutations_allowed()
        manga = self.database.get_manga(manga_id, include_logical_counts=False)
        metadata_row = self.database.get_series_metadata(manga_id)
        metadata = (metadata_row or {}).get("data") or {}
        releases = self.database.list_all_chapters(manga_id)
        reclassified = 0
        for release_id, volume in whole_book_reclassifications(releases):
            if self.database.set_release_book(release_id, volume):
                reclassified += 1
        if reclassified:
            logger.info(
                "Recognised %s whole-book titles as volumes for %s",
                reclassified,
                manga_id,
            )
            releases = self.database.list_all_chapters(manga_id)
        decision = decide_unit_strategy(
            manga=manga,
            metadata=metadata,
            releases=releases,
            translation_enabled=bool(self.settings.translation_enabled),
            auto_unit_strategy=bool(getattr(self.settings, "auto_unit_strategy", True)),
        )
        unmonitored = 0
        cancelled = 0
        if decision.action in {"switch", "maintain"}:
            if decision.action == "switch":
                self.database.update_manga(
                    manga_id,
                    {
                        "series_unit_override": "volumes",
                        "series_unit_strategy": decision.record(),
                    },
                )
                logger.info("Following %s as volumes: %s", manga_id, decision.reason)
            # Keep chapter monitoring available for confirmed-map fallback.
            # Unit selection prevents ordinary chapter grabs; it must not erase
            # the operator's monitoring choices or cancel an accepted recovery.
            cancelled = self.database.cancel_queued_chapter_jobs(manga_id)

        return {
            "manga_id": manga_id,
            "action": decision.action,
            "unit": decision.unit,
            "reason": decision.reason,
            "switched": decision.action == "switch",
            "reclassified": reclassified,
            "unmonitored_chapters": unmonitored,
            "cancelled_jobs": cancelled,
            "translation_used": decision.translation_used,
            "languages": list(decision.languages),
            "volumes": list(decision.volumes),
        }

    async def create_missing_download_jobs(
        self, manga_id: str, chapter_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Select candidates and create jobs atomically against delete operations."""

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            # Settle chapters-vs-volumes before any grab, so a volume-only
            # edition is not queued as chapter Wanted.
            self.apply_unit_strategy(manga_id)
            self._rerank_queued_jobs_locked(manga_id)
            manga = self.database.get_manga(manga_id)
            covered = self._chapters_covered_by_books(manga)
            self.database.expire_release_blocks()
            jobs: list[dict[str, Any]] = []
            candidates = self.database.preferred_download_candidates(
                manga_id, chapter_ids
            )
            candidates = self._volume_first_candidates(manga_id, candidates)
            for chapter in candidates:
                # Persisted indexer offers are visible as releases, but only
                # registered download providers can turn one into a job.
                # A torrent/usenet offer must go through its own acquisition
                # path after the book match has been verified.
                if not self.can_download_release(chapter):
                    continue
                # A fully blocked slot stays visible in Wanted but never
                # re-queues automatically; History retry unblocks explicitly.
                if chapter.get("blocked"):
                    continue
                # A chapter inside a book the library already holds is not
                # missing: fetching it again only builds a second edition.
                if covered and _chapter_int(chapter) in covered:
                    continue
                try:
                    jobs.append(
                        self.database.create_job(
                            manga_id,
                            chapter["id"],
                            manga["preferred_language"],
                            origin="volume-fallback"
                            if chapter.get("assembly_fallback")
                            else "monitor",
                        )
                    )
                except ValueError as exc:
                    # One release the queue refuses (unresolved numbering)
                    # must not cost the series every other slot.
                    logger.warning(
                        "Skipped release %s of %s: %s", chapter["id"], manga_id, exc
                    )
            return jobs

    def _volume_first_candidates(
        self, manga_id: str, candidates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Only recover mapped chapters after the whole-book path is exhausted."""
        from tankarr.chapter_mapping import series_decimal_labels
        from tankarr.series_unit import is_volume_release, select_releases

        manga = self.database.get_manga(manga_id)
        metadata = (self.database.get_series_metadata(manga_id) or {}).get("data") or {}
        releases = self.database.list_all_chapters(manga_id)
        unit = select_releases(
            manga,
            metadata,
            releases,
            canonical_labels=series_decimal_labels(
                manga, metadata, releases, self.database.chapter_map(manga_id)
            ),
        )[0]["unit"]
        if unit != "volumes":
            return candidates
        books = {
            str(row.get("volume"))
            for row in candidates
            if is_volume_release(row)
            and not row.get("blocked")
            and self.can_download_release(row)
        }
        pending = {
            str(n)
            for n in self.database.pending_book_volumes([manga_id]).get(manga_id, set())
        }
        current = self.database.preferred_missing_releases(manga_id)
        pending.update(
            str(row.get("volume"))
            for row in current
            if is_volume_release(row) and row.get("queue_status")
        )
        assembling = {
            str(row.get("volume"))
            for row in current
            if not is_volume_release(row) and row.get("queue_status")
        }
        if self.settings.assemble_books_automatically:
            from tankarr.series_units import load_series_units

            assembling.update(
                str(group["volume"])
                for group in load_series_units(self.database, manga_id)["books"]
                if group.get("can_assemble")
            )
        attempts = self.database.wanted_attempts(manga_id)
        indexers_enabled = bool(
            (
                self.settings.prowlarr_enabled
                and self.settings.prowlarr_url
                and self.settings.prowlarr_api_key
            )
            or self.settings.internet_archive_enabled
        )
        result = []
        for row in candidates:
            if is_volume_release(row):
                if str(row.get("volume")) not in assembling:
                    result.append(row)
                continue
            volume = str(row.get("volume") or "")
            if (
                not self.settings.assemble_books_automatically
                or volume in books | pending
            ):
                continue
            if indexers_enabled and not any(
                attempt.get("channel") == "indexer_book"
                and attempt.get("outcome") in {"not_offered", "unavailable"}
                for attempt in attempts.get(f"volume:{volume}", [])
            ):
                continue
            result.append({**row, "assembly_fallback": True})
        return result

    def _chapters_covered_by_books(self, manga: dict[str, Any]) -> set[int]:
        """Integer chapters that owned books cover (map or declared edition).

        The candidate query knows the catalogue map; it does not know the
        declared edition split, so the canonical index decides here.
        """

        manga_id = str(manga["id"])
        if not effective_edition_book_count(manga):
            return set()
        metadata_row = self.database.get_series_metadata(manga_id)
        index = build_chapter_index(
            manga,
            (metadata_row or {}).get("data") or {},
            self.database.list_chapters(manga_id, str(manga["preferred_language"])),
            chapter_map=self.database.chapter_map(manga_id),
        )
        covered: set[int] = set()
        for slot in index.get("slots") or []:
            if not slot.get("covered_by_volume") or slot.get("downloaded"):
                continue
            number = _chapter_int(slot)
            if number is not None:
                covered.add(number)
        return covered

    def can_download_release(self, chapter: dict[str, Any]) -> bool:
        """Whether this process has a provider that can fetch the release."""

        return (
            not self._strict_provider_registry
            or str(chapter.get("provider") or "") in self.providers
        )

    def _rerank_queued_jobs_locked(self, manga_id: str) -> int:
        queued = self.database.queued_job_targets(manga_id)
        if not queued:
            return 0
        replacements: dict[int, str] = {}
        manual_job_ids = self.database.manual_queued_job_ids(manga_id)
        eligible_job_ids: set[int] = set(manual_job_ids)
        # An upgrade's slot already has a file, so it is never "missing".
        for job_id, selected_id in self._queued_upgrade_targets(manga_id).items():
            eligible_job_ids.add(job_id)
            if queued.get(job_id) != selected_id:
                replacements[job_id] = selected_id
        for candidate in self.database.preferred_missing_releases(manga_id):
            if not self.can_download_release(candidate):
                continue
            job_id = candidate.get("queue_job_id")
            if candidate.get("queue_status") != "queued" or job_id is None:
                continue
            eligible_job_ids.add(int(job_id))
            if int(job_id) in manual_job_ids or candidate.get("blocked"):
                continue
            selected_id = str(candidate["id"])
            if queued.get(int(job_id)) != selected_id:
                replacements[int(job_id)] = selected_id
        changed = self.database.retarget_queued_jobs(manga_id, replacements)
        for job_id in sorted(set(queued) - eligible_job_ids):
            try:
                self.database.cancel_job(job_id)
            except (KeyError, ValueError):
                continue
            changed += 1
        return changed

    def _queued_upgrade_targets(self, manga_id: str) -> dict[int, str]:
        """The release each queued automatic upgrade should fetch now.

        A job that is missing from the result is no longer an upgrade: the
        ranking changed, or the file it was to replace is gone.
        """

        jobs = [
            self.database.get_job(job_id)
            for job_id in self.database.queued_job_ids_with_origin(manga_id, "upgrade")
        ]
        if not jobs:
            return {}
        from tankarr.source_upgrade import series_upgrade_candidates

        candidates = {
            str(release["id"])
            for release in series_upgrade_candidates(
                self.database, self.settings, self.database.get_manga(manga_id)
            )
            if self.can_download_release(release)
        }
        targets: dict[int, str] = {}
        for job in jobs:
            chapter_id = str(job["chapter_id"])
            try:
                if self.database.get_chapter(chapter_id)["downloaded"]:
                    # Already published: the job only has to finish.
                    targets[int(job["id"])] = chapter_id
                    continue
                old = self.database.get_chapter(str(job["supersedes_chapter_id"]))
            except KeyError:
                continue
            if not old["downloaded"]:
                continue
            selected = candidates.intersection(
                self.database.slot_release_ids(manga_id, chapter_id)
            )
            if selected:
                targets[int(job["id"])] = selected.pop()
        return targets

    def _queued_job_is_acquisition_allowed(
        self,
        manga_id: str,
        chapter_id: str,
        job_id: int,
        *,
        origin: object,
    ) -> bool:
        if str(origin or "automatic").casefold() == "manual":
            return True
        if str(origin or "").casefold() == "upgrade":
            return self._queued_upgrade_targets(manga_id).get(job_id) == chapter_id
        if any(
            self.can_download_release(candidate)
            and candidate.get("queue_status") == "queued"
            and int(candidate.get("queue_job_id") or 0) == job_id
            for candidate in self.database.preferred_missing_releases(
                manga_id, [chapter_id]
            )
        ):
            return True
        return False

    async def rerank_queued_jobs(self, manga_id: str) -> int:
        """Refresh queued release choices without interrupting active work."""

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            return self._rerank_queued_jobs_locked(manga_id)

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
        fault["detail"] = redact_secrets(f"{type(exc).__name__}: {exc}")[:300]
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

    @staticmethod
    def _within_book_count(number: object, volume_count: int | None) -> bool:
        """Whether a book number can belong to an edition of this many books."""

        try:
            value = int(str(number))
        except (TypeError, ValueError):
            return False
        return value >= 1 and (not volume_count or value <= int(volume_count))

    async def _reconcile_release_units(self, manga_id: str) -> list[str]:
        """Reclassify sources that number whole volumes as chapters.

        Evidence comes from the catalogue counts, the chapter map, and the
        page counts of files already on disk. Must run under the mutation lock.
        """

        manga = self.database.get_manga(manga_id, include_logical_counts=False)
        metadata_row = self.database.get_series_metadata(manga_id)
        canonical = (metadata_row or {}).get("data") or {}
        releases = self.database.list_all_chapters(manga_id)
        restored = self.database.restore_reclassified_chapters(
            misclassified_explicit_chapters(
                manga,
                canonical,
                releases,
            )
        )
        if restored:
            logger.info(
                "Restored %s explicit chapters misclassified as books for %s",
                restored,
                manga_id,
            )
            releases = self.database.list_all_chapters(manga_id)
        repaired = self.database.repair_reclassified_releases(manga_id)
        if repaired:
            logger.info(
                "Repaired %s reclassified volume releases of %s", repaired, manga_id
            )
        metadata_hint = canonical
        try:
            hint_volumes = int(metadata_hint.get("volume_count") or 0) or None
            hint_chapters = int(metadata_hint.get("chapter_count") or 0) or None
        except (TypeError, ValueError):
            hint_volumes = hint_chapters = None
        as_books = self.database.reclassify_mapped_ranges_as_volumes(
            manga_id, volume_count=hint_volumes, chapter_total=hint_chapters
        )
        if as_books:
            logger.info(
                "Chapter-range files of %s are the mapped volumes %s",
                manga_id,
                ", ".join(as_books),
            )
            repaired_ranges = True
        else:
            repaired_ranges = False
        volume_count = canonical.get("volume_count")
        chapter_total = canonical.get("chapter_count") or integer_chapter_total(
            self.database.chapter_map(manga_id)
        )
        try:
            volume_count = int(volume_count) if volume_count else None
            chapter_total = int(chapter_total) if chapter_total else None
        except (TypeError, ValueError):
            return []
        if not volume_count or not chapter_total:
            return ["mapped-ranges"] if repaired_ranges else []
        if restored:
            # Webtoon tiles can be longer than a printed book. Once their
            # explicit chapter titles repaired the unit, page count must not
            # immediately convert them back in the same refresh.
            await self._relabel_reclassified_books(manga_id)
            return [f"explicit-chapters:{restored}"]
        releases = self.database.list_all_chapters(manga_id)
        root = self._series_root(manga_id)
        page_counts: dict[str, list[int]] = {}
        sampled: dict[str, int] = {}
        for release in releases:
            source = release_source(release)
            path = release.get("library_path")
            if (
                not release.get("downloaded")
                or not path
                or str(release.get("release_unit") or "chapter") != "chapter"
                or str(release.get("volume") or "").strip()
                or sampled.get(source, 0) >= 4
            ):
                continue
            try:
                archive = self._recorded_library_path(str(path), root)
                pages = await asyncio.to_thread(count_archive_pages, archive)
            except Exception:  # noqa: BLE001 - evidence is optional
                continue
            sampled[source] = sampled.get(source, 0) + 1
            page_counts.setdefault(source, []).append(pages)
        verdicts = volume_numbered_providers(
            releases,
            volume_count=volume_count,
            chapter_total=chapter_total,
            page_counts=page_counts,
        )
        reclassified: list[str] = []
        # Page counts are the strongest evidence: a 450-page "Ch. 1" is a book.
        from tankarr.release_kind import classify_release

        booked = 0
        for release in releases:
            if str(release.get("release_unit") or "chapter") == "volume":
                continue
            # The page threshold distinguishes most books from chapters, but
            # long-scroll episodes and unusually long printed chapters can
            # exceed it.  Reuse the same explicit-title evidence that repairs
            # persisted mistakes so a later refresh cannot classify the row
            # as a book again.
            explicit_chapter = misclassified_explicit_chapters(
                manga,
                canonical,
                [{**release, "release_unit": "volume"}],
            )
            if explicit_chapter:
                continue
            kind = classify_release(
                title=str(release.get("title") or release.get("chapter") or ""),
                pages=release.get("pages"),
            )
            if kind.kind != "volume" or "pages" not in " ".join(kind.evidence):
                continue
            number = kind.volume
            if number is None and volume_count == 1:
                number = "1"
            if number is None:
                continue
            # "Chapter 235" of a work bound in ten books is not book 235. A
            # number past the edition's last is the chapter's own, misread.
            if not self._within_book_count(number, volume_count):
                continue
            if self.database.set_release_book(str(release["id"]), str(number)):
                booked += 1
        if booked:
            reclassified.append(f"pages:{booked}")
        for verdict in verdicts:
            changed = self.database.reclassify_provider_releases_as_volumes(
                manga_id, verdict.provider, release_ids=verdict.release_ids
            )
            if changed:
                reclassified.append(verdict.provider)
                logger.info(
                    "Reclassified %s releases of %s as volumes: %s",
                    changed,
                    verdict.provider,
                    verdict.reason,
                )
        if repaired_ranges and "mapped-ranges" not in reclassified:
            reclassified = [*reclassified, "mapped-ranges"]
        if reclassified:
            await self._relabel_reclassified_books(manga_id)
        return reclassified

    async def reconcile_persisted_explicit_chapters(self) -> dict[str, int]:
        """Repair historical chapter rows before the library organizer runs.

        Release-unit inference is normally refreshed per series.  On an upgrade,
        however, an old volume classification can make two chapter files claim
        the same book destination before any refresh is possible.  This pass is
        deliberately limited to the strongest, local evidence: the release title
        explicitly says chapter and its number agrees with the stored source
        chapter.  It performs no network or archive work.
        """

        series_checked = 0
        restored = 0
        async with self._mutation_lock:
            for manga in self.database.list_manga():
                manga_id = str(manga["id"])
                metadata_row = self.database.get_series_metadata(manga_id)
                metadata = (metadata_row or {}).get("data") or {}
                matches = misclassified_explicit_chapters(
                    manga,
                    metadata,
                    self.database.list_all_chapters(manga_id),
                )
                series_checked += 1
                restored += self.database.restore_reclassified_chapters(matches)
        if restored:
            logger.info(
                "Restored %s persisted explicit chapters across %s series",
                restored,
                series_checked,
            )
        return {"series_checked": series_checked, "restored": restored}

    async def _relabel_reclassified_books(self, manga_id: str) -> dict[str, Any]:
        """Rewrite the ComicInfo of files whose unit just changed, then tell the reader.

        A chapter-range file that became volume 3 still carries
        "<Title>Chapter 19-27" inside the archive; readers label books from
        that, not from Tankarr's rows. Must run under the mutation lock.
        """

        try:
            report = await asyncio.to_thread(
                self._publish_metadata_to_library_locked, manga_id
            )
        except Exception as exc:  # noqa: BLE001 - labels are best effort
            logger.warning("Could not relabel the books of %s: %s", manga_id, exc)
            return {"updated": 0, "updated_paths": [], "errors": [str(exc)]}
        for updated_path in report.get("updated_paths") or []:
            try:
                await self._sync_imported_path_with_komga(Path(updated_path))
            except Exception as exc:  # noqa: BLE001 - reader rescans on its own
                logger.debug("Reader sync skipped for %s: %s", updated_path, exc)
        if report.get("updated"):
            logger.info(
                "Relabelled %s books of %s after reclassification",
                report["updated"],
                manga_id,
            )
        return report

    async def failover_failed_release(self, job_id: int) -> list[dict[str, Any]]:
        """Blocklist one failed release and queue the slot's next candidate.

        Mirrors Sonarr's failed-download handling: the failing release is
        excluded from automatic selection and the same logical slot falls back
        to the next preferred release, typically from another provider.
        Infrastructure failures are exempt: the job stays failed for History,
        and the next Wanted pass re-queues the same preferred release.
        """

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            try:
                job = self.database.get_job(job_id)
            except KeyError:
                return []
            if job["status"] != "failed":
                return []
            failure_name = str(job.get("failure_code") or "")
            if job.get("failure_scope") == REVIEW:
                # A fault of this host says nothing about the release or its
                # source, and another release would meet it too.
                return []
            if (
                job.get("failure_scope") == "service"
                or failure_name in self.TRANSIENT_FAILURE_NAMES
            ):
                # A restarting engine must not condemn a good release, so the
                # release is not blocked. The source is still counted apart:
                # "temporarily unavailable" over and over is a broken source,
                # and it stops being the first choice for this work.
                try:
                    transient_chapter = self.database.get_chapter(
                        str(job["chapter_id"])
                    )
                except KeyError:
                    return []
                self.database.record_source_failure(
                    str(job["manga_id"]),
                    _release_source_key(transient_chapter),
                    reason=str(job.get("message") or ""),
                    transient=True,
                )
                return []
            manga_id = str(job["manga_id"])
            chapter_id = str(job["chapter_id"])
            blocked = self.database.block_release(
                chapter_id,
                reason=str(job.get("message") or "Download failed"),
                expires_in=OUTAGE_BLOCK if failure_name in OUTAGE_BLOCK_CODES else None,
            )
            if blocked is None:
                return []
            # A source that keeps failing on this work stops being tried first;
            # every healthy source is preferred until it imports again.
            try:
                failed_chapter = self.database.get_chapter(chapter_id)
            except KeyError:
                failed_chapter = None
            if failed_chapter is not None:
                failures = self.database.record_source_failure(
                    manga_id,
                    _release_source_key(failed_chapter),
                    reason=str(job.get("message") or ""),
                )
                if failures == self.database.SOURCE_DEMOTION_FAILURES:
                    logger.info(
                        "Source %s keeps failing on %s: preferring other sources",
                        failed_chapter.get("source_name")
                        or failed_chapter.get("provider"),
                        manga_id,
                    )
            slot_ids = self.database.slot_release_ids(manga_id, chapter_id)
            if not slot_ids:
                return []
            return [
                self.database.create_job(
                    manga_id,
                    candidate["id"],
                    str(job["requested_language"]),
                    origin="failover",
                )
                for candidate in self.database.preferred_download_candidates(
                    manga_id, slot_ids
                )
                if not candidate.get("blocked")
            ]

    def list_wanted(self) -> list[dict[str, Any]]:
        """Every monitored canonical slot absent from the managed library."""

        with self.database.read_snapshot():
            return self._list_wanted_snapshot()

    def _list_wanted_snapshot(self) -> list[dict[str, Any]]:
        now = cache_now()
        inputs = self.database.wanted_inputs()
        all_attempts = inputs["wanted_attempts"]
        active_by_manga: dict[str, dict[str, list[dict[str, Any]]]] = {}
        # Partition once. Walking every active job inside each series made a
        # warm rebuild O(series * jobs), despite reusing the static card cache.
        for active in inputs["active_jobs"].values():
            chapter = canonical_number(active.get("chapter"))
            volume = canonical_number(active.get("volume"))
            slot_key = (
                f"chapter:{chapter}"
                if chapter is not None
                else f"volume:{volume}"
                if volume is not None
                else f"release:{active['chapter_id']}"
            )
            active_by_manga.setdefault(str(active["manga_id"]), {}).setdefault(
                slot_key, []
            ).append(active)
        wanted: list[dict[str, Any]] = []
        seen_manga: set[str] = set()
        for manga in inputs["manga"]:
            manga_id = str(manga["id"])
            seen_manga.add(manga_id)
            metadata_row = inputs["metadata"].get(manga_id)
            metadata = metadata_row["data"] if metadata_row else manga.get("metadata")
            volume_overrides = inputs["volume_overrides"].get(manga_id, {})
            chapter_map = inputs["chapter_maps"].get(manga_id, [])
            active_by_slot = active_by_manga.get(manga_id, {})

            ranking = self.database.ranking_for(manga)
            blocked = inputs["blocked"].get(manga_id, {})
            demoted = inputs["demoted_sources"].get(manga_id, frozenset()) | inputs.get(
                "demoted_global", frozenset()
            )
            health = inputs.get("source_health") or {}
            indexer_volumes = inputs["indexer_volumes"].get(manga_id, set())
            pending_volumes = (inputs.get("pending_volumes") or {}).get(manga_id, set())
            release_count, downloaded_count, release_updated_at = inputs[
                "release_revisions"
            ].get(manga_id, (0, 0, ""))
            attempts_by_slot = all_attempts.get(manga_id, {})
            unobtainable_volumes = _unobtainable_volumes(attempts_by_slot)
            static_revision = (
                str(self.settings.preferred_unit),
                repr(ranking),
                str(manga.get("updated_at") or ""),
                release_count,
                downloaded_count,
                release_updated_at,
                str((metadata_row or {}).get("last_enriched_at") or ""),
                # Dates arrive between two metadata refreshes.
                repr((metadata or {}).get("volume_releases")),
                tuple(sorted(volume_overrides.items())),
                tuple(
                    (
                        item.source,
                        item.volumes,
                        item.chapters,
                        item.exact,
                        item.release_date,
                    )
                    for item in chapter_map
                ),
                tuple(
                    sorted(
                        (chapter_id, item["reason"], item["created_at"])
                        for chapter_id, item in blocked.items()
                    )
                ),
                tuple(sorted(indexer_volumes)),
                tuple(sorted(pending_volumes)),
                tuple(sorted(unobtainable_volumes)),
            )
            with self._wanted_series_cache_lock:
                cached = self._wanted_series_cache.get(manga_id)
            source_keys = cached[3] if cached is not None else frozenset()
            revision = (
                *static_revision,
                *_wanted_ranking_revision(source_keys, demoted, health),
            )
            if cached is not None and cached[0] == revision and cached[2] > now:
                entry = self._wanted_entry_with_active_jobs(
                    cached[1], active_by_slot, attempts_by_slot
                )
                if entry is not None:
                    wanted.append(entry)
                continue

            # Decoding every release in the library dominated even a warm
            # Wanted request. A cache hit needs only the grouped revision and
            # live-job rows above; fetch summaries solely for a series
            # whose static chapter map actually changed.
            releases = self.database.list_chapter_summaries(
                manga_id, str(manga["preferred_language"])
            )
            source_keys = frozenset(
                key for release in releases for key in release_source_keys(release)
            )
            revision = (
                *static_revision,
                *_wanted_ranking_revision(source_keys, demoted, health),
            )

            indexed_manga = {
                **manga,
                "_unit_context": {
                    "preferred": self.settings.preferred_unit,
                    "indexer_volumes": indexer_volumes,
                    "unobtainable_volumes": unobtainable_volumes,
                    "pending_volumes": pending_volumes,
                },
            }
            chapter_index = build_chapter_index(
                indexed_manga,
                metadata,
                releases,
                volume_overrides,
                chapter_map=chapter_map,
            )

            hosts = official_hosts(
                (metadata or {}).get("official_links"),
                language=str(manga.get("preferred_language") or ""),
            )
            blocked = {**ranking.refusals(releases, hosts), **blocked}
            candidates: list[dict[str, Any]] = []
            synthetic: list[dict[str, Any]] = []
            # Only completed works have a final catalogue boundary.
            frontier = completed_chapter_limit(
                metadata=metadata,
                status=publication_summary(manga, metadata)["status"],
                chapter_total=manga.get("expected_count_override")
                if str(manga.get("expected_count_unit_override") or "").casefold()
                == "chapter"
                else None,
            )
            for slot in chapter_index["slots"]:
                if slot.get("replaceable") and slot["monitored"]:
                    # A hand-built book off the edition's size: the shelf
                    # keeps it, the hunt looks for the edition's own copy.
                    synthetic.append(
                        {
                            "id": f"replace:{manga_id}:{slot['key']}",
                            "manga_id": manga_id,
                            "volume": slot["volume"],
                            "chapter": None,
                            "title": f"Replacing a hand-built book: {slot['replaceable']}",
                            "language": manga["preferred_language"],
                            "provider": "expected",
                            "groups": [],
                            "publish_at": None,
                            "source_url": "",
                            "pages": None,
                            "version": None,
                            "monitored": True,
                            "downloaded": False,
                            "library_path": None,
                            "queue_job_id": None,
                            "queue_status": None,
                            "expected": True,
                            "evidence": "replace_hand_built",
                        }
                    )
                    continue
                if (
                    not slot["expected"]
                    or slot["downloaded"]
                    or not slot["monitored"]
                    or slot.get("covered_by_volume")
                    or slot.get("covered_by_chapters")
                    or slot.get("covered_unmapped")
                ):
                    continue
                if frontier is not None and beyond_chapter_limit(slot, frontier):
                    continue
                if slot["available"]:
                    monitored_releases = [
                        release
                        for release in slot["releases"]
                        if slot.get("volume_monitor_state") == "monitored"
                        or release.get("monitored")
                    ]
                    if not monitored_releases:
                        continue
                    unblocked = [
                        release
                        for release in monitored_releases
                        if str(release["id"]) not in blocked
                    ]
                    if unblocked:
                        chosen = ranking.best(
                            unblocked,
                            preferred_source=manga.get("preferred_source_key"),
                            official_hosts=hosts,
                            demoted_sources=demoted,
                            health=health,
                        )
                    else:
                        chosen = ranking.best(
                            monitored_releases,
                            official_hosts=hosts,
                            health=health,
                            preferred_source=manga.get("preferred_source_key"),
                        )
                    if chosen is None:
                        continue
                    selected = dict(chosen)
                    if unblocked:
                        selected["blocked"] = False
                        selected["block_reason"] = None
                    else:
                        selected["blocked"] = True
                        selected["block_reason"] = blocked.get(
                            str(selected["id"]), {}
                        ).get("reason")
                    selected["queue_job_id"] = None
                    selected["queue_status"] = None
                    selected["_wanted_slot_key"] = str(slot["key"])
                    candidates.append(selected)
                    continue
                unit = (
                    "volume"
                    if slot["chapter"] is None and slot["volume"]
                    else "chapter"
                )
                synthetic.append(
                    {
                        "id": f"expected:{manga_id}:{slot['key']}",
                        "manga_id": manga_id,
                        "volume": slot["volume"],
                        "chapter": slot["chapter"],
                        "title": f"Expected {unit} — release not indexed",
                        "language": manga["preferred_language"],
                        "provider": "expected",
                        "groups": [],
                        "publish_at": None,
                        "source_url": "",
                        "pages": None,
                        "version": None,
                        "monitored": True,
                        "downloaded": False,
                        "library_path": None,
                        "queue_job_id": None,
                        "queue_status": None,
                        "expected": True,
                        "evidence": slot["evidence"],
                    }
                )
            unresolved = (
                int(chapter_index["unresolved_expected_count"])
                if manga["monitor_mode"] in BACKLOG_MONITOR_MODES
                else 0
            )
            # A paywalled episode at the official source is not missing: the
            # library is exactly as far as the publisher lets it be, the way a
            # not-yet-aired episode is not missing in Sonarr. It never joins
            # Wanted - the series page already shows the lock
            # - and it must not inflate the missing counter that tells the
            # operator how much work the library still has.
            locked = min(
                unresolved,
                int((chapter_index.get("dropped_releases") or {}).get("locked") or 0),
            )
            unresolved -= locked
            # A monitored work that no source lists and whose size no
            # catalogue knows has nothing to put in a row - and is exactly
            # the series that would otherwise vanish from Wanted while its
            # library stays empty. It gets a series-level entry so the
            # indexers are asked for it and the operator sees the verdict.
            no_sources = (
                not releases
                and not unresolved
                and not candidates
                and not synthetic
                and manga["monitor_mode"] in BACKLOG_MONITOR_MODES
            )
            # Keep the full Wanted contract without decoding the import and
            # numbering history of every release of every monitored work.
            full_candidates = self.database.chapters_by_ids(
                str(chapter["id"]) for chapter in candidates
            )
            candidates = [
                {**full_candidates[str(chapter["id"])], **chapter}
                for chapter in candidates
            ]
            static_entry = (
                None
                if not candidates
                and not synthetic
                and not unresolved
                and not no_sources
                else {
                    "manga": {
                        "id": manga["id"],
                        "title": manga["title"],
                        "provider": manga.get("provider", "catalogue"),
                        "source_name": manga.get("source_name"),
                        "cover_url": manga.get("cover_url")
                        or (
                            series_artwork_url(
                                str(manga["id"]), metadata_row.get("artwork_sha256")
                            )
                            if metadata_row and metadata_row.get("artwork_sha256")
                            else None
                        ),
                        "preferred_language": manga["preferred_language"],
                        "monitor_mode": manga["monitor_mode"],
                        # An automatic search reads its rules from here.
                        "quality_profile_id": manga.get("quality_profile_id"),
                        "status_override": manga.get("status_override"),
                    },
                    "chapters": sorted([*candidates, *synthetic], key=_wanted_sort_key),
                    "unmapped_expected_count": unresolved,
                    "unmapped_locked_count": locked,
                    "no_sources": no_sources,
                    "expected_count": chapter_index["expected_count"],
                    "expected_source": chapter_index["expected_source"],
                }
            )
            with self._wanted_series_cache_lock:
                self._wanted_series_cache[manga_id] = (
                    revision,
                    static_entry,
                    next_publication(releases, since=now, include_ranking=True),
                    source_keys,
                )
            entry = self._wanted_entry_with_active_jobs(
                static_entry, active_by_slot, attempts_by_slot
            )
            if entry is not None:
                wanted.append(entry)
        with self._wanted_series_cache_lock:
            for manga_id in self._wanted_series_cache.keys() - seen_manga:
                del self._wanted_series_cache[manga_id]
        return wanted

    @staticmethod
    def _wanted_entry_with_active_jobs(
        entry: dict[str, Any] | None,
        active_by_slot: dict[str, list[dict[str, Any]]],
        attempts_by_slot: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any] | None:
        """Attach the live facts a cached Wanted entry cannot hold.

        The entry is cached against a revision of the series' releases, but a
        recovery attempt changes neither the releases nor that revision: what
        each channel answered has to be joined here, next to the active jobs,
        or a cache hit would keep showing a slot as never searched.
        """

        from tankarr.wanted_recovery import slot_key_for, slot_verdict

        if entry is None:
            return None
        attempts_by_slot = attempts_by_slot or {}
        chapters: list[dict[str, Any]] = []
        for cached in entry["chapters"]:
            chapter = dict(cached)
            slot_key = str(chapter.pop("_wanted_slot_key", "")) or slot_key_for(chapter)
            active = min(
                active_by_slot.get(slot_key, []),
                key=lambda job: (
                    job["status"] == "queued",
                    int(job["job_id"]),
                ),
                default=None,
            )
            if active is not None:
                chapter["queue_job_id"] = int(active["job_id"])
                chapter["queue_status"] = str(active["status"])
            chapter["slot_key"] = slot_key
            chapter["recovery"] = slot_verdict(attempts_by_slot.get(slot_key, []))
            chapters.append(chapter)
        result = {**entry, "chapters": chapters}
        if entry.get("no_sources"):
            result["recovery"] = slot_verdict(attempts_by_slot.get(SERIES_SLOT, []))
        return result

    async def remove_release_source(
        self, manga_id: str, provider: str, provider_manga_id: str
    ) -> dict[str, Any]:
        """Unmap one source entry from a series and forget what it offered.

        Files it already delivered stay: they are the library's. Only its
        undownloaded releases go, so a side work mapped by mistake stops
        competing for the series' slots at once.
        """

        def mapped_source() -> dict[str, Any]:
            for item in self.database.list_release_sources(manga_id):
                if (
                    str(item.get("provider")) == provider
                    and str(item.get("provider_manga_id")) == provider_manga_id
                ):
                    return item
            raise KeyError(provider_manga_id)

        self.assert_mutations_allowed(db_only=True)
        manga = self.database.get_manga(manga_id)
        mapped_source()
        release_ids: list[str] = []
        source = self.providers.get(provider)
        if source is not None:
            try:
                listed = await source.list_chapters(
                    provider_manga_id, str(manga["preferred_language"])
                )
                release_ids = [str(item["id"]) for item in listed if item.get("id")]
            except Exception as exc:  # noqa: BLE001 - the mapping still goes
                logger.info(
                    "Could not list %s before unmapping it: %s",
                    provider_manga_id,
                    exc,
                )
        async with self._mutation_lock:
            self.assert_mutations_allowed(db_only=True)
            # Another request may have unmapped it while the source answered.
            mapping = mapped_source()
            forgotten = self.database.forget_source_releases(
                manga_id,
                provider=provider,
                source_name=str(mapping.get("source_name") or "") or None,
                release_ids=release_ids,
            )
            self.database.delete_release_source(manga_id, provider, provider_manga_id)
            self.database.add_release_source_rejection(
                manga_id, provider, provider_manga_id, "unmapped by the operator"
            )
            # The series payload and the Wanted cache are keyed by the
            # releases' revision, which the forgotten rows just changed.
            return {
                "manga_id": manga_id,
                "provider": provider,
                "provider_manga_id": provider_manga_id,
                "title": mapping.get("title"),
                "source_name": mapping.get("source_name"),
                "releases_forgotten": forgotten,
            }

    async def delete_manga(
        self,
        manga_id: str,
        *,
        delete_files: bool = False,
        confirmation_snapshot: str | None = None,
    ) -> dict[str, Any]:
        async with self._mutation_lock:
            result = await self._finish_import_thread(
                self._delete_manga_locked, manga_id, delete_files, confirmation_snapshot
            )
        result["komga_scan"] = await self._request_komga_reconciliation(
            result.pop("_has_paths")
            and not result["cleanup_errors"]
            and not result["quarantine_files_remaining"]
        )
        return result

    def _delete_manga_locked(
        self, manga_id: str, delete_files: bool, confirmation_snapshot: str | None
    ) -> dict[str, Any]:
        self.assert_mutations_allowed(db_only=not delete_files)
        manga = self.database.get_manga(manga_id)
        chapters = self.database.list_all_chapters(manga_id)
        paths: list[Path] = []
        if delete_files:
            preview, paths = self._build_manga_deletion_preview(manga, chapters)
            if not confirmation_snapshot:
                raise StaleMangaDeletionError(
                    "Deleting series files requires a fresh server preview and "
                    "its confirmation snapshot."
                )
            if not hmac.compare_digest(confirmation_snapshot, str(preview["snapshot"])):
                raise StaleMangaDeletionError(
                    "Series or library files changed since confirmation; "
                    "review the deletion preview and confirm again."
                )
        self.database.assert_manga_deletion_ready(manga_id)
        quarantine = self._stage_library_files(paths)
        try:
            deleted = self.database.delete_manga_record(
                manga_id, quarantine.operation_id
            )
        except Exception as exc:
            self._handle_deletion_database_exception(quarantine, exc)
            raise
        file_result = self._commit_file_quarantine(quarantine)
        return {
            "manga_id": manga_id,
            "deleted": True,
            "delete_files": delete_files,
            **file_result,
            "chapters_deleted": deleted["chapters_deleted"],
            "jobs_deleted": deleted["jobs_deleted"],
            "_has_paths": bool(paths),
        }

    async def enqueue_manga_deletion(
        self, manga_id: str, *, delete_files: bool = False
    ) -> dict[str, Any]:
        """Commit the removal and its cleanup scope without touching the library."""
        self.assert_mutations_allowed(db_only=True)
        request_id = uuid.uuid4().hex
        deleted = await self._finish_import_thread(
            lambda: self.database.delete_manga_record(
                manga_id,
                deferred_scope=(
                    request_id,
                    lambda manga: str(self.roots.folder_of_series(manga)),
                )
                if delete_files
                else None,
            )
        )
        return {
            "manga_id": manga_id,
            "deleted": True,
            "delete_files": delete_files,
            "cleanup_pending": delete_files,
            "deletion_id": request_id if delete_files else None,
            "files_deleted": 0,
            "files_missing": 0,
            "directories_removed": 0,
            "cleanup_errors": [],
            "quarantine_files_remaining": 0,
            "quarantine_path": None,
            "komga_scan": {"triggered": False},
            **deleted,
        }

    async def process_series_deletions(self) -> None:
        """Retry durable filesystem work; reader reconciliation has its own journal."""
        for request in self.database.pending_series_deletions():
            if request["retry_after"] > datetime.now(UTC).timestamp():
                continue
            try:
                async with self._mutation_lock:
                    self.assert_mutations_allowed()
                    await self._finish_import_thread(
                        self._finish_series_deletion, request
                    )
                await self._request_komga_reconciliation(True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - durable retry for offline storage
                self.database.retry_series_deletion(
                    request["id"],
                    f"{type(exc).__name__}: {exc}",
                    datetime.now(UTC).timestamp()
                    + min(3600, 30 * 2 ** min(request["attempts"], 7)),
                )
                logger.warning("Series cleanup %s deferred: %s", request["id"], exc)

    def _finish_series_deletion(self, request: dict[str, Any]) -> None:
        scope = request["scope"]
        folder = self.roots.folder_of_series(scope["manga"])
        if scope["library_root"] != str(folder):
            raise UnsafeLibraryPath("Library configuration changed since removal")
        try:
            self.database.get_manga(request["manga_id"], include_logical_counts=False)
        except KeyError:
            pass
        else:
            raise UnsafeLibraryPath("Series was added again; its files are protected")
        _, paths = self._build_manga_deletion_preview(
            scope["manga"], scope["chapters"], job_paths=scope["job_paths"]
        )
        for path in paths:
            if path.exists() and path.stat().st_mtime_ns > scope["requested_at_ns"]:
                raise UnsafeLibraryPath("Library file changed after series removal")
        quarantine = self._stage_library_files(paths)
        try:
            self.database.finish_series_deletion(request["id"], quarantine.operation_id)
        except Exception as exc:
            self._handle_deletion_database_exception(quarantine, exc)
            raise
        self._commit_file_quarantine(quarantine)

    async def preview_manga_deletion(self, manga_id: str) -> dict[str, Any]:
        """Return the exact, freshness-bound scope of a destructive series delete."""

        self.assert_mutations_allowed()
        # This is an optimistic, read-only snapshot.  It must not wait behind a
        # provider refresh, metadata publication, or another long mutation: the
        # destructive endpoint rebuilds the same snapshot while holding the
        # mutation lock and rejects it if the database or filesystem changed.
        # Running the library scan in a worker also keeps unrelated API
        # requests responsive if the library storage is briefly slow.
        return await asyncio.to_thread(self._preview_manga_deletion_snapshot, manga_id)

    def _preview_manga_deletion_snapshot(self, manga_id: str) -> dict[str, Any]:
        manga = self.database.get_manga(manga_id)
        chapters = self.database.list_all_chapters(manga_id)
        self.database.assert_manga_deletion_ready(manga_id)
        preview, _ = self._build_manga_deletion_preview(manga, chapters)
        return preview

    def _build_manga_deletion_preview(
        self,
        manga: dict[str, Any],
        chapters: list[dict[str, Any]],
        *,
        job_paths: dict[str, list[str]] | None = None,
    ) -> tuple[dict[str, Any], list[Path]]:
        """Build a deletion scope and token while the caller holds the mutation lock."""

        manga_id = str(manga["id"])
        root = self._series_root(manga)
        paths = self._library_paths_for_chapters(manga, chapters, job_paths=job_paths)
        for directory in {path.parent for path in paths if path.suffix == ".cbz"}:
            for suffix in MANAGED_ARTWORK_SUFFIXES:
                candidate = directory / f"cover{suffix}"
                if candidate.exists():
                    paths.append(self._confined_artwork_sidecar(candidate, root))
        paths = sorted(set(paths), key=str)
        self._assert_library_paths_not_shared(
            manga_id,
            {str(chapter["id"]) for chapter in chapters},
            paths,
        )

        path_states = [self._deletion_path_state(path, root) for path in paths]
        languages: list[dict[str, Any]] = []
        for language in sorted(
            {str(chapter.get("language") or "unknown") for chapter in chapters}
        ):
            selected = [
                chapter
                for chapter in chapters
                if str(chapter.get("language") or "unknown") == language
            ]
            language_paths = self._library_paths_for_chapters(manga, selected)
            language_states = [
                self._deletion_path_state(path, root) for path in language_paths
            ]
            downloaded_keys = {
                self._deletion_logical_chapter_key(chapter)
                for chapter in selected
                if chapter.get("downloaded")
            }
            languages.append(
                {
                    "language": language,
                    "chapters": len(
                        {
                            self._deletion_logical_chapter_key(chapter)
                            for chapter in selected
                        }
                    ),
                    "chapter_releases": len(selected),
                    "downloaded_chapters": len(downloaded_keys),
                    "files": len(language_states),
                    "existing_files": sum(
                        bool(state["exists"]) for state in language_states
                    ),
                    "missing_files": sum(
                        not bool(state["exists"]) for state in language_states
                    ),
                }
            )

        snapshot_scope = {
            "version": 1,
            "manga_id": manga_id,
            "chapters": [
                {
                    "id": str(chapter["id"]),
                    "language": str(chapter.get("language") or "unknown"),
                    "volume": chapter.get("volume"),
                    "chapter": chapter.get("chapter"),
                    "downloaded": bool(chapter.get("downloaded")),
                    "library_path": chapter.get("library_path"),
                }
                for chapter in sorted(chapters, key=lambda item: str(item["id"]))
            ],
            "paths": path_states,
        }
        snapshot = hashlib.sha256(
            json.dumps(
                snapshot_scope,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        downloaded_keys = {
            (
                str(chapter.get("language") or "unknown"),
                *self._deletion_logical_chapter_key(chapter),
            )
            for chapter in chapters
            if chapter.get("downloaded")
        }
        preview = {
            "manga_id": manga_id,
            "title": str(manga.get("title") or manga_id),
            "snapshot": snapshot,
            "chapters": sum(int(item["chapters"]) for item in languages),
            "chapter_releases": len(chapters),
            "downloaded_chapters": len(downloaded_keys),
            "files": len(path_states),
            "existing_files": sum(bool(state["exists"]) for state in path_states),
            "missing_files": sum(not bool(state["exists"]) for state in path_states),
            "size_bytes": sum(int(state.get("size") or 0) for state in path_states),
            "languages": languages,
        }
        return preview, paths

    @staticmethod
    def _deletion_logical_chapter_key(
        chapter: dict[str, Any],
    ) -> tuple[str, str]:
        number = str(chapter.get("chapter") or "").strip()
        if not number:
            return ("id", str(chapter["id"]))
        return (str(chapter.get("volume") or ""), number)

    @staticmethod
    def _deletion_path_state(path: Path, root: Path) -> dict[str, Any]:
        relative = path.relative_to(root).as_posix()
        try:
            stat = path.stat()
        except FileNotFoundError:
            return {"path": relative, "exists": False}
        return {
            "path": relative,
            "exists": True,
            "size": stat.st_size,
            "modified_ns": stat.st_mtime_ns,
            "changed_ns": stat.st_ctime_ns,
            "device": stat.st_dev,
            "inode": stat.st_ino,
        }

    async def delete_chapter_file(
        self, manga_id: str, chapter_id: str
    ) -> dict[str, Any]:
        async with self._mutation_lock:
            # Keep the lock until the filesystem transaction finishes, even
            # when the HTTP client disconnects during a slow library audit.
            result = await self._finish_import_thread(
                self._delete_chapter_file_locked, manga_id, chapter_id
            )
        result["komga_scan"] = await self._request_komga_reconciliation(
            result.pop("_has_paths")
            and not result["cleanup_errors"]
            and not result["quarantine_files_remaining"]
        )
        return result

    def _delete_chapter_file_locked(
        self, manga_id: str, chapter_id: str
    ) -> dict[str, Any]:
        self.assert_mutations_allowed()
        manga = self.database.get_manga(manga_id)
        chapter = self.database.get_chapter(chapter_id)
        if chapter["manga_id"] != manga_id:
            raise KeyError(chapter_id)
        paths = self._library_paths_for_chapters(manga, [chapter])
        self._assert_library_paths_not_shared(manga_id, {chapter_id}, paths)
        self.database.assert_chapter_file_deletion_ready(manga_id, chapter_id)
        quarantine = self._stage_library_files(paths)
        try:
            reset = self.database.reset_chapter_file(
                manga_id, chapter_id, quarantine.operation_id
            )
        except Exception as exc:
            self._handle_deletion_database_exception(quarantine, exc)
            raise
        file_result = self._commit_file_quarantine(quarantine)
        return {
            "manga_id": manga_id,
            "chapter_id": chapter_id,
            **file_result,
            "chapters_reset": reset["chapters_reset"],
            "jobs_deleted": reset["jobs_deleted"],
            "_has_paths": bool(paths),
        }

    def align_chapter_contents(self, manga_id: str) -> dict[str, Any]:
        """Prove, page by page, which book each loose chapter file is inside.

        The map and the sources' volume tags are claims about numbers; the
        pages are not. Every downloaded chapter is compared with the book the
        map (then the source's tag, then any other book on the shelf) says
        holds it, and the verdict is recorded: ``inside`` with the book,
        ``outside`` of every book tried, ``ambiguous`` in between,
        ``unreadable`` when either archive has no readable pages. Signatures
        of a book are cached by its content hash, so a shelf is read once.
        Nothing is deleted here; the retirement rules read the verdicts.
        """

        from tankarr import content_alignment as content
        from tankarr.source_numbering import title_volume

        manga = self.database.get_manga(manga_id)
        releases = self.database.list_chapters(manga_id, manga["preferred_language"])
        books: dict[str, dict[str, Any]] = {}
        loose: list[dict[str, Any]] = []
        for release in releases:
            if not release.get("downloaded") or not release.get("library_path"):
                continue
            if str(release.get("release_unit") or "chapter") == "volume":
                volume = canonical_number(release.get("volume")) or str(
                    release.get("volume") or ""
                )
                if volume:
                    books.setdefault(volume, release)
            elif release.get("chapter"):
                loose.append(release)
        summary = {"manga_id": manga_id, "checked": 0, "verdicts": {}}
        if not books or not loose:
            return summary
        root = self._series_root(manga)
        metadata_row = self.database.get_series_metadata(manga_id)
        index = build_chapter_index(
            manga,
            (metadata_row or {}).get("data") or {},
            releases,
            chapter_map=self.database.chapter_map(manga_id),
        )
        mapped: dict[str, str] = {}
        for slot in [
            *(index.get("slots") or []),
            *(index.get("mapped_chapter_slots") or []),
        ]:
            volume = slot.get("duplicate_of_volume") or slot.get("volume")
            if not volume:
                continue
            for release in slot.get("releases") or []:
                mapped[str(release["id"])] = canonical_number(volume) or str(volume)
        existing = self.database.content_alignment(manga_id)
        cache: dict[str, list[int]] = {}

        def content_key(release: dict[str, Any]) -> str:
            """The content hash of a file, or its path, size and mtime when a
            legacy row never recorded one: enough to notice a replacement."""

            sha = str(release.get("library_sha256") or "")
            if sha:
                return sha
            try:
                path = self._recorded_library_path(str(release["library_path"]), root)
                stat = path.stat()
            except (OSError, UnsafeLibraryPath, ValueError):
                return ""
            return f"{path}:{stat.st_size}:{stat.st_mtime_ns}"

        keys = {volume: content_key(release) for volume, release in books.items()}
        shelf_hash = hashlib.sha256(
            "|".join(f"{volume}:{keys[volume]}" for volume in sorted(books)).encode()
        ).hexdigest()

        def book_signatures(volume: str) -> list[int]:
            key = keys[volume]
            if key in cache:
                return cache[key]
            signatures = self.database.book_page_signatures(key) if key else None
            if signatures is None:
                signatures = content.page_signatures(
                    self._recorded_library_path(
                        str(books[volume]["library_path"]), root
                    )
                )
                if key and signatures:
                    self.database.record_book_page_signatures(key, signatures)
            cache[key] = signatures
            return signatures

        rank = {content.INSIDE: 3, content.AMBIGUOUS: 2, content.OUTSIDE: 1}
        for release in loose:
            release_id = str(release["id"])
            chapter_key = content_key(release)
            previous = existing.get(release_id)
            if (
                previous
                and chapter_key
                and previous.get("chapter_sha256") == chapter_key
                and (
                    (
                        previous.get("verdict") == content.INSIDE
                        and previous.get("book_sha256")
                        == keys.get(str(previous.get("volume")), "")
                    )
                    or (
                        previous.get("verdict") != content.INSIDE
                        and previous.get("book_sha256") == shelf_hash
                    )
                )
            ):
                summary["verdicts"][release_id] = previous["verdict"]
                continue
            candidates: list[str] = []
            tagged = title_volume(release.get("title"))
            for volume in (mapped.get(release_id), str(tagged) if tagged else None):
                if volume and volume in books and volume not in candidates:
                    candidates.append(volume)
            candidates.extend(
                volume for volume in sorted(books) if volume not in candidates
            )
            chapter_signatures = content.page_signatures(
                self._recorded_library_path(str(release["library_path"]), root)
            )
            best: tuple[str, Any] | None = None
            for volume in candidates:
                alignment = content.align(chapter_signatures, book_signatures(volume))
                if alignment.verdict == content.INSIDE:
                    best = (volume, alignment)
                    break
                if best is None or rank.get(alignment.verdict, 0) > rank.get(
                    best[1].verdict, 0
                ):
                    best = (volume, alignment)
            volume, alignment = best if best else ("", content.align([], []))
            self.database.record_content_alignment(
                manga_id,
                release_id,
                volume=volume if alignment.verdict == content.INSIDE else "",
                alignment=alignment.as_dict(),
                chapter_sha256=chapter_key,
                book_sha256=(
                    keys[volume] if alignment.verdict == content.INSIDE else shelf_hash
                ),
            )
            summary["checked"] += 1
            summary["verdicts"][release_id] = alignment.verdict
        return summary

    def content_blocks_retirement(
        self, manga_id: str, chapter_ids: Iterable[str]
    ) -> set[str]:
        """The chapter files whose pages were not found inside a book.

        A verdict of ``outside`` or ``ambiguous`` vetoes the automatic
        retirement of that file whatever the map says; ``inside`` allows it;
        an unreadable archive, or a chapter never checked, leaves the map's
        word as it was. That word counts only when a person or a reading of the
        book gave it: a chapter placed by a map Tankarr read from a website is
        kept until its pages are found inside the book the map names.
        """

        from tankarr import content_alignment as content
        from tankarr.assembly_provenance import proven_assembly
        from tankarr.chapter_map import AUTOMATIC_BOUNDARY_SOURCES, canonical_label

        rows = self.database.content_alignment(manga_id)
        unconfirmed: dict[str, set[str]] = {}
        for entry in self.database.chapter_map(manga_id):
            if entry.exact and entry.source in AUTOMATIC_BOUNDARY_SOURCES:
                for label in entry.chapters:
                    unconfirmed.setdefault(label, set()).update(entry.volumes)
        assembled: set[str] = set()
        if unconfirmed:
            manga = self.database.get_manga(manga_id)
            for release in self.database.list_chapters(
                manga_id, manga["preferred_language"]
            ):
                proof = release.get("downloaded") and proven_assembly(release)
                if proof:
                    assembled.update(map(str, proof["chapter_ids"]))
        blocked: set[str] = set()
        for chapter_id in map(str, chapter_ids):
            row = rows.get(chapter_id) or {}
            verdict = row.get("verdict")
            if verdict in {content.OUTSIDE, content.AMBIGUOUS}:
                blocked.add(chapter_id)
            elif unconfirmed and chapter_id not in assembled:
                label = canonical_label(
                    self.database.get_chapter(chapter_id)["chapter"]
                )
                volumes = unconfirmed.get(label or "")
                if volumes and (
                    verdict != content.INSIDE or str(row.get("volume")) not in volumes
                ):
                    blocked.add(chapter_id)
        return blocked

    async def retire_redundant_chapter_files(self, manga_id: str) -> dict[str, Any]:
        """Once every book of a series is on disk, its loose chapter files are
        redundant by definition and go, so the reader shows the books in
        order and nothing else (Billy Bat: 20 books beside 147 chapter files).
        Must be called outside the mutation lock."""

        from tankarr.chapter_mapping import build_chapter_index

        if self.settings.book_upgrade_enabled:
            # Series-wide retirement must never bypass the per-volume proof.
            return {
                "manga_id": manga_id,
                "deleted": 0,
                "errors": [],
                "reason": "book upgrades use verified duplicate cleanup",
            }
        mode = self.settings.retire_redundant_chapters
        if mode == "off":
            return {
                "manga_id": manga_id,
                "deleted": 0,
                "errors": [],
                "reason": "retirement disabled",
            }
        manga = self.database.get_manga(manga_id)
        releases = self.database.list_chapters(
            manga_id, str(manga["preferred_language"])
        )
        loose = [
            r
            for r in releases
            if r.get("downloaded")
            and str(r.get("release_unit") or "chapter") != "volume"
            and r.get("chapter")
        ]
        if not loose:
            return {
                "manga_id": manga_id,
                "deleted": 0,
                "errors": [],
                "reason": "no chapter files",
            }
        metadata_row = self.database.get_series_metadata(manga_id)
        index = build_chapter_index(
            manga,
            (metadata_row or {}).get("data") or {},
            releases,
            chapter_map=self.database.chapter_map(manga_id),
        )
        if index.get("unit") != "volume":
            return {
                "manga_id": manga_id,
                "deleted": 0,
                "errors": [],
                "reason": "chapter unit",
            }
        books = [
            slot
            for slot in index.get("slots") or []
            if slot.get("expected") and not slot.get("chapter")
        ]
        if not books or not all(slot.get("downloaded") for slot in books):
            return {
                "manga_id": manga_id,
                "deleted": 0,
                "errors": [],
                "reason": "books missing",
            }
        # The books are on the shelf; the pages say whether each chapter file
        # is in one of them. A file whose pages no book holds is not
        # redundant, whatever the map says (Nana: 81-84 never collected).
        await asyncio.to_thread(self.align_chapter_contents, manga_id)
        vetoed = self.content_blocks_retirement(
            manga_id, [str(release["id"]) for release in loose]
        )
        if mode == "verified":
            vetoed |= self.retirement_unverified_chapters(
                manga_id, releases, loose, index
            )
        if vetoed:
            logger.info(
                "Kept %d chapter files of %s: their pages are not inside any book",
                len(vetoed),
                manga.get("title"),
            )
        keep = [release for release in loose if str(release["id"]) not in vetoed]
        if not keep:
            return {
                "manga_id": manga_id,
                "deleted": 0,
                "errors": [],
                "reason": "pages not inside the books",
            }
        outcome = await self.delete_chapter_files(
            manga_id,
            [str(release["id"]) for release in keep],
            recycle=self.settings.retire_recycle,
        )
        for error in outcome.get("errors") or []:
            logger.info(
                "Could not retire a chapter of %s: %s", manga.get("title"), error
            )
        if outcome.get("deleted"):
            logger.info(
                "Retired %d chapter files of %s: every book is in the library",
                outcome["deleted"],
                manga.get("title"),
            )
        return {"manga_id": manga_id, **outcome, "reason": None}

    def retirement_unverified_chapters(
        self,
        manga_id: str,
        releases: list[dict[str, Any]],
        loose: list[dict[str, Any]],
        index: dict[str, Any],
    ) -> set[str]:
        """Read-only check of the books a retirement
        would rely on. Only a chapter proven inside a sound book may go:

        - its content verdict is ``inside`` (missing/unreadable rows veto);
        - at least 80% of its pages matched;
        - the book it matched is the one the map assigns, when the map has one;
        - that book is the only downloaded book with its volume number;
        - that book holds at least 90% of the chapters the map assigns to it;
        - the series has no downloaded book without a volume number.
        Nothing is written; vetoed files simply stay.
        """

        from tankarr import content_alignment as content

        ids = [str(release["id"]) for release in loose]
        books: dict[str, int] = {}
        unnumbered = False
        for release in releases:
            if not release.get("downloaded"):
                continue
            if str(release.get("release_unit") or "chapter") != "volume":
                continue
            volume = canonical_number(release.get("volume")) or str(
                release.get("volume") or ""
            )
            if not volume:
                unnumbered = True
                continue
            books[volume] = books.get(volume, 0) + 1
        if unnumbered:
            return set(ids)
        mapped: dict[str, str] = {}
        for slot in [
            *(index.get("slots") or []),
            *(index.get("mapped_chapter_slots") or []),
        ]:
            volume = slot.get("duplicate_of_volume") or slot.get("volume")
            if not volume:
                continue
            for release in slot.get("releases") or []:
                mapped[str(release["id"])] = canonical_number(volume) or str(volume)
        rows = self.database.content_alignment(manga_id)
        proven: dict[str, str] = {}
        vetoed: set[str] = set()
        for chapter_id in ids:
            row = rows.get(chapter_id) or {}
            volume = canonical_number(row.get("volume")) or str(row.get("volume") or "")
            pages = int(row.get("pages") or 0)
            matched = int(row.get("matched_pages") or 0)
            if (
                row.get("verdict") != content.INSIDE
                or not volume
                or pages <= 0
                or matched < 0.8 * pages
                or (mapped.get(chapter_id) and mapped[chapter_id] != volume)
                or books.get(volume, 0) != 1
            ):
                vetoed.add(chapter_id)
            else:
                proven[chapter_id] = volume
        for volume in set(proven.values()):
            assigned = [cid for cid in ids if mapped.get(cid) == volume]
            held = [cid for cid in assigned if proven.get(cid) == volume]
            if assigned and len(held) < 0.9 * len(assigned):
                vetoed.update(cid for cid, vol in proven.items() if vol == volume)
        return vetoed

    async def delete_chapter_files(
        self, manga_id: str, chapter_ids: list[str], *, recycle: bool = False
    ) -> dict[str, Any]:
        """Delete several chapter files of one series with a single safety scan.

        The shared-path guard walks the whole library and the pending queue, so
        deleting hundreds of chapters one call at a time is quadratic. Failures
        are collected per chapter: one unsafe file never blocks the others.
        """

        async with self._mutation_lock:
            result = await self._finish_import_thread(
                self._delete_chapter_files_locked, manga_id, chapter_ids, recycle
            )
        await self._request_komga_reconciliation(result["any_file_removed"])
        return result

    def _delete_chapter_files_locked(
        self, manga_id: str, chapter_ids: list[str], recycle: bool
    ) -> dict[str, Any]:
        self.assert_mutations_allowed()
        manga = self.database.get_manga(manga_id)
        chapters = []
        for chapter_id in chapter_ids:
            chapter = self.database.get_chapter(chapter_id)
            if chapter["manga_id"] != manga_id:
                raise KeyError(chapter_id)
            chapters.append(chapter)
        if not chapters:
            return {"deleted": 0, "errors": [], "any_file_removed": False}
        self._assert_library_paths_not_shared(
            manga_id,
            {str(chapter["id"]) for chapter in chapters},
            self._library_paths_for_chapters(manga, chapters),
        )
        deleted = 0
        errors: list[str] = []
        any_file_removed = False
        for chapter in chapters:
            chapter_id = str(chapter["id"])
            try:
                paths = self._library_paths_for_chapters(manga, [chapter])
                self.database.assert_chapter_file_deletion_ready(manga_id, chapter_id)
                quarantine = self._stage_library_files(
                    paths, disposition="retain" if recycle else "delete"
                )
                try:
                    self.database.reset_chapter_file(
                        manga_id, chapter_id, quarantine.operation_id
                    )
                except Exception as exc:
                    self._handle_deletion_database_exception(quarantine, exc)
                    raise
                file_result = self._commit_file_quarantine(quarantine)
            except Exception as exc:  # noqa: BLE001 - keep retiring the rest
                errors.append(f"{chapter_id}: {exc}")
                continue
            deleted += 1
            any_file_removed = any_file_removed or (
                bool(paths)
                and not file_result["cleanup_errors"]
                and not file_result["quarantine_files_remaining"]
            )
        return {
            "deleted": deleted,
            "errors": errors,
            "any_file_removed": any_file_removed,
        }

    async def delete_volume_files(
        self,
        manga_id: str,
        volume: str,
        language: str | None = None,
        expected_downloaded_count: int | None = None,
        expected_downloaded_chapter_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        async with self._mutation_lock:
            result = await self._finish_import_thread(
                self._delete_volume_files_locked,
                manga_id,
                volume,
                language,
                expected_downloaded_count,
                expected_downloaded_chapter_ids,
            )
        result["komga_scan"] = await self._request_komga_reconciliation(
            result.pop("_has_paths")
            and not result["cleanup_errors"]
            and not result["quarantine_files_remaining"]
        )
        return result

    def _delete_volume_files_locked(
        self,
        manga_id: str,
        volume: str,
        language: str | None,
        expected_downloaded_count: int | None,
        expected_downloaded_chapter_ids: list[str] | None,
    ) -> dict[str, Any]:
        self.assert_mutations_allowed()
        manga = self.database.get_manga(manga_id)
        selected_language = language or manga["preferred_language"]
        chapters = self.database.list_volume_chapters(
            manga_id, volume, selected_language
        )
        downloaded_count = sum(bool(chapter["downloaded"]) for chapter in chapters)
        if (
            expected_downloaded_count is not None
            and downloaded_count != expected_downloaded_count
        ):
            raise StaleVolumeDeletionError(
                "Volume changed since confirmation: expected "
                f"{expected_downloaded_count} downloaded files, found "
                f"{downloaded_count}. Review and confirm again."
            )
        if expected_downloaded_count is not None and (
            expected_downloaded_chapter_ids is None
        ):
            raise StaleVolumeDeletionError(
                "Volume confirmation snapshot is incomplete; review and confirm again."
            )
        if expected_downloaded_chapter_ids is not None:
            expected_snapshot = sorted(expected_downloaded_chapter_ids)
            current_snapshot = sorted(
                str(chapter["id"]) for chapter in chapters if chapter["downloaded"]
            )
            if expected_snapshot != current_snapshot:
                raise StaleVolumeDeletionError(
                    "Volume changed since confirmation; review and confirm again."
                )
        paths = self._library_paths_for_chapters(manga, chapters)
        self._assert_library_paths_not_shared(
            manga_id,
            {chapter["id"] for chapter in chapters},
            paths,
        )
        self.database.assert_volume_file_deletion_ready(
            manga_id, volume, selected_language
        )
        quarantine = self._stage_library_files(paths)
        try:
            reset = self.database.reset_volume_files(
                manga_id,
                volume,
                selected_language,
                quarantine.operation_id,
            )
        except Exception as exc:
            self._handle_deletion_database_exception(quarantine, exc)
            raise
        file_result = self._commit_file_quarantine(quarantine)
        return {
            "manga_id": manga_id,
            "volume": volume,
            "language": selected_language,
            "chapters_matched": len(chapters),
            **file_result,
            "chapters_reset": reset["chapters_reset"],
            "jobs_deleted": reset["jobs_deleted"],
            "_has_paths": bool(paths),
        }

    def chapter_covered_books(self, manga_id: str) -> list[int]:
        """Book numbers held only as loose chapters: every chapter the exact,
        confirmed map assigns to the book is on disk, the book itself is not.
        A chapter the map places in two books makes both ambiguous."""

        from tankarr.chapter_map import canonical_label, chapters_by_volume
        from tankarr.chapter_mapping import is_volume_release

        manga = self.database.get_manga(manga_id)
        releases = self.database.list_chapters(manga_id, manga["preferred_language"])
        by_volume = chapters_by_volume(self.database.chapter_map(manga_id))
        claims: dict[str, int] = {}
        for labels in by_volume.values():
            for label in labels:
                claims[label] = claims.get(label, 0) + 1
        owned_chapters: set[str] = set()
        owned_books: set[str] = set()
        for release in releases:
            if not release.get("downloaded"):
                continue
            if is_volume_release(release):
                owned_books.add(canonical_label(release.get("volume")) or "")
            elif (label := canonical_label(release.get("chapter"))) is not None:
                owned_chapters.add(label)
        return sorted(
            int(volume)
            for volume, labels in by_volume.items()
            if volume.isdigit()
            and volume not in owned_books
            and labels <= owned_chapters
            and all(claims[label] == 1 for label in labels)
        )

    def duplicate_chapter_files(self, manga_id: str) -> list[dict[str, Any]]:
        """Downloaded chapter files whose content is also inside an owned volume."""

        manga = self.database.get_manga(manga_id)
        releases = self.database.list_chapters(manga_id, manga["preferred_language"])
        metadata_row = self.database.get_series_metadata(manga_id)
        metadata = metadata_row["data"] if metadata_row else manga.get("metadata")
        volume_overrides = {
            item["volume_key"]: item["state"]
            for item in self.database.list_volume_monitor_overrides(manga_id)
        }
        index = build_chapter_index(
            manga,
            metadata,
            releases,
            volume_overrides,
            chapter_map=self.database.chapter_map(manga_id),
        )
        duplicates: list[dict[str, Any]] = []
        for slot in index["slots"]:
            volume = slot.get("duplicate_of_volume")
            if not volume:
                continue
            for release in slot["releases"]:
                if release.get("downloaded"):
                    duplicates.append({**release, "duplicate_of_volume": volume})

        def is_whole_book(release: dict[str, Any]) -> bool:
            """A tankobon, not merely a file with no chapter number on it.

            Treating any unnumbered release as a whole book let a 263 KB
            fragment named "cUnknown-<id>" stand in for V.B. Rose volume 9 and
            condemn the six real chapters filed under it. Only a release the
            provider actually delivered as a volume covers anything.
            """

            return str(release.get("release_unit") or "chapter") == "volume"

        owns_whole_books = any(
            release.get("downloaded") and is_whole_book(release) for release in releases
        )
        if owns_whole_books:
            # What matters is owning the book, not what the series is counted
            # in: Baby Steps is measured in chapters and still holds 44 whole
            # tankobon, whose 425 chapter files sat beside them unnoticed
            # because this ran only for a volumes index. Chapter files inside
            # an owned book (Yawara: chapters 138-174 next to volumes 13-15)
            # are found from the rows themselves, with the map's exact entries
            # only. A book the map does not describe, or a suspect one, covers
            # nothing here.
            from tankarr.chapter_map import coverage_for_chapter

            map_entries = self.database.chapter_map(manga_id)
            reasons = self.suspect_covering_volumes(manga_id)
            # A book Tankarr did not download itself is not allowed to condemn
            # a chapter file: it cannot know what is inside it. Unless somebody
            # looked. A reading of its pages ("ocr") is exactly that evidence,
            # and it is why the reading exists, so a hand-imported book that
            # was read covers its chapters like any other.
            read_volumes = {
                str(volume)
                for entry in map_entries
                if entry.source == "ocr" and entry.exact
                for volume in entry.volumes
            }
            suspect = {
                volume
                for volume, reason in reasons.items()
                if reason != "Imported by hand" or str(volume) not in read_volumes
            }
            owned = {
                str(canonical_number(release.get("volume")))
                for release in releases
                if release.get("downloaded")
                and is_whole_book(release)
                and canonical_number(release.get("volume"))
            } - suspect
            seen = {str(item.get("id")) for item in duplicates}
            for release in releases:
                if not release.get("downloaded") or str(release.get("id")) in seen:
                    continue
                if (
                    str(release.get("release_unit") or "chapter") == "volume"
                    or not str(release.get("chapter") or "").strip()
                ):
                    continue
                coverage = coverage_for_chapter(
                    release.get("chapter"), map_entries, owned
                )
                if coverage.covered and coverage.exact and coverage.volume:
                    duplicates.append(
                        {**release, "duplicate_of_volume": coverage.volume}
                    )
        # Split chapter files retain their source labels (for example 28.1 and
        # 28.2). An assembled book records the exact source IDs it contains,
        # which proves those files too when its saved boundaries still match.
        from tankarr.assembly_provenance import proven_assembly

        suspect = set(self.suspect_covering_volumes(manga_id))
        proven_ids: dict[str, str] = {}
        for release in releases:
            proof = proven_assembly(release)
            if release.get("downloaded") and proof and proof["volume"] not in suspect:
                proven_ids.update(
                    (identifier, proof["volume"]) for identifier in proof["chapter_ids"]
                )
        seen = {str(release["id"]) for release in duplicates}
        for release in releases:
            identifier = str(release["id"])
            if (
                release.get("downloaded")
                and identifier in proven_ids
                and identifier not in seen
            ):
                duplicates.append(
                    {**release, "duplicate_of_volume": proven_ids[identifier]}
                )
        return duplicates

    SUSPECT_BOOK_PAGES = 600  # no single manga volume; a pack imported as "v1"

    def suspect_covering_volumes(self, manga_id: str) -> dict[str, str]:
        """Owned books whose contents cannot prove chapter coverage."""

        from tankarr.chapter_mapping import suspect_volume_reasons

        manga = self.database.get_manga(manga_id)
        return suspect_volume_reasons(
            self.database.list_chapters(manga_id, manga["preferred_language"]),
            page_limit=self.SUSPECT_BOOK_PAGES,
            chapter_map=self.database.chapter_map(manga_id),
        )

    def _book_opens(self, recorded: object, root: Path) -> bool:
        """Whether a recorded library file is on disk and, if an archive, intact."""

        if not recorded:
            return False
        try:
            path = self._recorded_library_path(str(recorded), root)
            if path.stat().st_size == 0:
                return False
            if path.suffix.casefold() in {".cbz", ".zip", ".epub"}:
                with zipfile.ZipFile(path) as archive:
                    return bool(archive.namelist()) and archive.testzip() is None
        except (OSError, UnsafeLibraryPath, zipfile.BadZipFile, zlib.error):
            return False
        return True

    def _volumes_with_readable_book(self, manga: dict[str, Any]) -> set[str]:
        """The volumes whose downloaded book is on disk and opens."""

        root = self._series_root(manga)
        readable: set[str] = set()
        for release in self.database.list_chapters(
            str(manga["id"]), manga["preferred_language"]
        ):
            if not (
                release.get("downloaded")
                and release.get("library_path")
                and str(release.get("release_unit") or "chapter") == "volume"
            ):
                continue
            if not self._book_opens(release["library_path"], root):
                continue
            readable.add(canonical_number(release.get("volume")))
        return readable

    async def delete_duplicate_chapter_files(
        self,
        manga_id: str,
        expected_chapter_ids: list[str] | None = None,
        *,
        only: set[str] | None = None,
        require_complete_book: bool = False,
        recycle: bool = False,
        volume: str | None = None,
    ) -> dict[str, Any]:
        async with self._mutation_lock:
            pending = asyncio.create_task(
                asyncio.to_thread(
                    self._delete_duplicate_chapter_files_locked,
                    manga_id,
                    expected_chapter_ids,
                    require_complete_book=require_complete_book,
                    only=only,
                    recycle=recycle,
                    volume=volume,
                )
            )
            cancelled = False
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    cancelled = True
            result = pending.result()
            if cancelled:
                raise asyncio.CancelledError
        has_paths = result.pop("_has_paths")
        result["komga_scan"] = await self._request_komga_reconciliation(
            has_paths
            and not result["cleanup_errors"]
            and not result["quarantine_files_remaining"]
        )
        return result

    def _bookmarks_into_covering_books(
        self, manga: dict[str, Any], chapters: list[dict[str, Any]]
    ) -> dict[str, tuple[str, dict[int, int]]]:
        """Where the bookmarks in retiring chapter files land in their books.

        A bookmarked page is looked up among the book's pages; when it is not
        found (a credits page), the bookmark goes to the first page the
        chapter shares with the book, or the book's first page. The result
        names per chapter the book and the page for every bookmarked page.
        """

        from tankarr import content_alignment as content

        pages: dict[str, set[int]] = {}
        for bookmark in self.database.bookmarks_in(item["id"] for item in chapters):
            pages.setdefault(str(bookmark["chapter_id"]), set()).add(
                int(bookmark["page_index"])
            )
        if not pages:
            return {}
        books = {
            canonical_number(release.get("volume")): release
            # Reversed: the first release of a volume wins.
            for release in reversed(
                self.database.list_chapters(
                    str(manga["id"]), manga["preferred_language"]
                )
            )
            if release.get("downloaded")
            and release.get("library_path")
            and str(release.get("release_unit") or "chapter") == "volume"
        }
        moves: dict[str, tuple[str, dict[int, int]]] = {}
        for source in chapters:
            bookmarked = pages.get(str(source["id"]))
            book = books.get(canonical_number(source["duplicate_of_volume"]))
            if not bookmarked or book is None:
                continue
            try:
                root = self._series_root(manga)
                chapter_pages, chapter_page_of = content.page_signatures_with_pages(
                    self._recorded_library_path(str(source["library_path"]), root)
                )
                book_pages, book_page_of = content.page_signatures_with_pages(
                    self._recorded_library_path(str(book["library_path"]), root)
                )
            except (OSError, UnsafeLibraryPath, ValueError):
                chapter_pages, chapter_page_of, book_pages, book_page_of = (
                    [],
                    [],
                    [],
                    [],
                )
            targets = {}
            for page in sorted(bookmarked):
                targets[page] = 0
                # A spread is two signatures and one page: look the page up
                # by its first signature, and answer with the book's page.
                if not book_pages or page not in chapter_page_of:
                    continue
                signature = chapter_pages[chapter_page_of.index(page)]
                distances = [
                    content._distance(candidate, signature) for candidate in book_pages
                ]
                if min(distances) <= content.MATCH_BITS:
                    targets[page] = book_page_of[distances.index(min(distances))]
                else:
                    first = content.align(chapter_pages, book_pages).first_index
                    targets[page] = book_page_of[first] if first else 0
            moves[str(source["id"])] = str(book["id"]), targets
        return moves

    def _verify_upgrade(
        self, manga: dict[str, Any], volume: str, chapters: list[dict[str, Any]]
    ) -> _UpgradeProof | None:
        """Read the actual archives under the mutation lock, ignoring cached alignments."""
        from tankarr.content_alignment import complete_chapter_ranges

        manga_id = str(manga["id"])
        books = [
            row
            for row in self.database.list_chapters(
                manga_id, manga["preferred_language"]
            )
            if row.get("downloaded")
            and row.get("release_unit") == "volume"
            and canonical_number(row.get("volume")) == canonical_number(volume)
        ]
        if len(books) != 1 or volume in self.suspect_covering_volumes(manga_id):
            return None
        root = self._series_root(manga)
        try:
            book = self._recorded_library_path(str(books[0]["library_path"]), root)
            ordered = sorted(chapters, key=lambda row: Decimal(str(row["chapter"])))
            sources = [
                (
                    str(row["id"]),
                    self._recorded_library_path(str(row["library_path"]), root),
                )
                for row in ordered
            ]
            digest = sha256(book)
            hashes = {str(path): sha256(path) for _, path in sources}
            ranges = complete_chapter_ranges(sources, book)
        except (OSError, ValueError, InvalidOperation, zipfile.BadZipFile):
            return None
        if not ranges:
            return None
        return _UpgradeProof(book, digest, hashes, str(books[0]["id"]), ranges)

    def _delete_duplicate_chapter_files_locked(
        self,
        manga_id: str,
        expected_chapter_ids: list[str] | None = None,
        *,
        only: set[str] | None = None,
        require_complete_book: bool = False,
        recycle: bool = False,
        volume: str | None = None,
        expected_file_sha256: dict[str, str] | None = None,
        assembled_bookmark_target: tuple[str, dict[str, tuple[int, int]]] | None = None,
    ) -> dict[str, Any]:
        """Retire proven duplicates while the caller holds the mutation lock.

        A book-scoped confirmation compares the complete reviewed set for that
        book. The internal ``only`` filter is applied after confirmation, as
        before, for callers that review the whole series.
        """

        self.assert_mutations_allowed()
        manga = self.database.get_manga(manga_id)
        chapters = self.duplicate_chapter_files(manga_id)
        if volume is not None:
            chapters = [
                chapter
                for chapter in chapters
                if canonical_number(chapter["duplicate_of_volume"])
                == canonical_number(volume)
            ]
        current = sorted(str(chapter["id"]) for chapter in chapters)
        if expected_chapter_ids is not None and (
            sorted(expected_chapter_ids) != current
        ):
            raise StaleVolumeDeletionError(
                "Duplicates changed since confirmation; review and confirm again."
            )
        if only is not None:
            chapters = [chapter for chapter in chapters if str(chapter["id"]) in only]
            current = sorted(str(chapter["id"]) for chapter in chapters)
        # A duplicate is only a duplicate while the other copy can be read.
        readable = self._volumes_with_readable_book(manga)
        chapters = [
            chapter
            for chapter in chapters
            if canonical_number(chapter["duplicate_of_volume"]) in readable
        ]
        current = sorted(str(chapter["id"]) for chapter in chapters)
        proof = None
        if require_complete_book and chapters:
            if not volume or only is not None or expected_chapter_ids is None:
                raise ValueError(
                    "A book upgrade requires the full set of chapters for one volume"
                )
            proof = self._verify_upgrade(manga, volume, chapters)
            if proof is None:
                chapters = []
            else:
                expected_file_sha256 = proof.chapter_hashes
                assembled_bookmark_target = (proof.book_id, proof.ranges)
        if not chapters:
            return {
                "manga_id": manga_id,
                "chapters_matched": 0,
                "files_deleted": 0,
                "chapters_reset": 0,
                "jobs_deleted": 0,
                "cleanup_errors": [],
                "quarantine_files_remaining": 0,
                "komga_scan": {"requested": False, "triggered": False},
                "_has_paths": False,
            }
        paths = self._library_paths_for_chapters(manga, chapters)
        self._assert_library_paths_not_shared(manga_id, set(current), paths)
        covering_bookmarks = (
            self._bookmarks_into_covering_books(manga, chapters)
            if assembled_bookmark_target is None
            else {}
        )
        quarantine = self._stage_library_files(
            paths, disposition="retain" if recycle else "delete"
        )
        try:
            if expected_file_sha256 is not None:
                moved = {str(original): staged for original, staged in quarantine.moved}
                if any(
                    original not in moved
                    or not hmac.compare_digest(sha256(moved[original]), digest)
                    for original, digest in expected_file_sha256.items()
                ):
                    raise UnsafeLibraryPath(
                        "Chapter bytes changed before retirement; source files were restored."
                    )
            if proof is not None and not hmac.compare_digest(
                sha256(proof.book), proof.digest
            ):
                raise UnsafeLibraryPath("Covering book changed during retirement")
            with (
                self.database.write_snapshot()
                if assembled_bookmark_target is not None or covering_bookmarks
                else nullcontext()
            ):
                reset = self.database.reset_chapter_files(
                    manga_id,
                    current,
                    quarantine.operation_id,
                    assembled_bookmark_target=assembled_bookmark_target,
                    covering_bookmarks=covering_bookmarks,
                )
        except Exception as exc:
            self._handle_deletion_database_exception(quarantine, exc)
            raise
        file_result = self._commit_file_quarantine(quarantine)
        result: dict[str, Any] = {
            "manga_id": manga_id,
            "chapters_matched": len(chapters),
            "volumes": sorted(
                {str(chapter["duplicate_of_volume"]) for chapter in chapters},
                key=lambda value: (len(value), value),
            ),
            **file_result,
            "chapters_reset": reset["chapters_reset"],
            "jobs_deleted": reset["jobs_deleted"],
        }
        result["_has_paths"] = bool(paths)
        return result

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

    async def publish_metadata_to_library(self, manga_id: str) -> dict[str, Any]:
        """Write enriched portable metadata into managed CBZ files.

        Reader applications are intentionally not contacted. They discover the
        atomic file updates through their own normal library scan.
        """

        async with self._mutation_lock:
            self.assert_mutations_allowed()
            return await self._finish_import_thread(
                self._publish_metadata_to_library_locked, manga_id
            )

    def _metadata_artwork_path(self, record: dict[str, Any] | None) -> Path | None:
        artwork_path = (record or {}).get("artwork_path")
        if not artwork_path:
            return None
        source = (self.settings.data_dir / str(artwork_path)).resolve()
        data_root = self.settings.data_dir.resolve()
        if (
            data_root not in source.parents
            or source.is_symlink()
            or not source.is_file()
            or source.suffix.casefold() not in READER_ARTWORK_SUFFIXES
        ):
            raise UnsafeLibraryPath("Unsafe metadata artwork cache path")
        return source

    @staticmethod
    def _replace_artwork_sidecar(source: Path, destination: Path) -> bool:
        """Install or update a small metadata sidecar without touching the CBZ."""

        if destination.is_symlink() or (
            destination.exists() and not destination.is_file()
        ):
            raise UnsafeLibraryPath(f"Unsafe artwork sidecar: {destination}")
        source_digest = sha256(source)
        if destination.is_file() and sha256(destination) == source_digest:
            return False
        partial = destination.with_name(
            f".{destination.name}.artwork-{uuid.uuid4().hex}.partial"
        )
        try:
            with source.open("rb") as reader, partial.open("xb") as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
            if sha256(partial) != source_digest or sha256(source) != source_digest:
                raise ValueError("Metadata artwork changed during publication")
            os.replace(partial, destination)
            fsync_directory(destination.parent)
            return True
        finally:
            partial.unlink(missing_ok=True)

    def _keep_replaced_cover(self, source: Path, destination: Path) -> None:
        """Recycle a different cover about to be overwritten: it may be the user's."""

        if (
            destination.is_file()
            and not destination.is_symlink()
            and sha256(destination) != sha256(source)
        ):
            self.recycle_leftover_artwork([destination])

    def _remove_alternate_sidecars(self, destination: Path) -> None:
        alternates = [
            alternate
            for suffix in (*READER_ARTWORK_SUFFIXES, ".tbn")
            if (alternate := destination.with_suffix(suffix)) != destination
            and alternate.is_file()
            and not alternate.is_symlink()
        ]
        if alternates:
            self.recycle_leftover_artwork(alternates)
        fsync_directory(destination.parent)

    def _publish_metadata_to_library_locked(self, manga_id: str) -> dict[str, Any]:
        manga = self.database.get_manga(manga_id)
        root = self._series_root(manga)
        metadata_record = self.database.get_series_metadata(manga_id)
        canonical = (metadata_record or {}).get("data") or {}
        volumes = {
            item["volume_key"]: item
            for item in self.database.list_volume_metadata(manga_id)
        }
        series_directories: set[Path] = set()
        checked = 0
        updated = 0
        series_covers_written = 0
        book_covers_written = 0
        covers_unchanged = 0
        updated_paths: list[str] = []
        errors: list[dict[str, str]] = []
        for chapter in self.database.list_all_chapters(manga_id):
            if not chapter.get("downloaded") or not chapter.get("library_path"):
                continue
            path = self._recorded_library_path(str(chapter["library_path"]), root)
            if path.suffix.casefold() != ".cbz":
                errors.append(
                    {
                        "chapter_id": str(chapter["id"]),
                        "error": f"Portable metadata requires CBZ: {path.name}",
                    }
                )
                continue
            series_directories.add(path.parent)
            checked += 1
            try:
                snapshot = read_comic_info(path)
                enriched_chapter = dict(chapter)
                volume_record = volumes.get(
                    publication_metadata_key(chapter, canonical)
                )
                enriched_chapter["metadata"] = (volume_record or {}).get("data", {})
                comic_info = build_comic_info(
                    manga, enriched_chapter, int(snapshot["page_count"])
                )
                result = replace_comic_info(
                    path,
                    comic_info,
                    before_replace=metadata_index_hook(self.settings.data_dir, chapter),
                )
                if result["changed"]:
                    self.database.record_metadata_rewrite(
                        str(chapter["id"]), path, str(result["sha256"])
                    )
                    updated += 1
                    updated_paths.append(str(path))
                volume_artwork = self._metadata_artwork_path(volume_record)
                if volume_artwork is not None:
                    destination = path.with_suffix(".jpg")
                    self._keep_replaced_cover(volume_artwork, destination)
                    if self._replace_artwork_sidecar(volume_artwork, destination):
                        book_covers_written += 1
                    else:
                        covers_unchanged += 1
                    self._remove_alternate_sidecars(destination)
            except Exception as exc:  # noqa: BLE001 - report one bad book
                errors.append(
                    {
                        "chapter_id": str(chapter["id"]),
                        "error": f"{type(exc).__name__}: {exc}"[:500],
                    }
                )
        try:
            series_artwork = self._metadata_artwork_path(metadata_record)
            if series_artwork is not None:
                for directory in sorted(series_directories, key=str):
                    destination = directory / "cover.jpg"
                    self._keep_replaced_cover(series_artwork, destination)
                    if self._replace_artwork_sidecar(series_artwork, destination):
                        series_covers_written += 1
                    else:
                        covers_unchanged += 1
                    self._remove_alternate_sidecars(destination)
        except Exception as exc:  # noqa: BLE001 - preserve book metadata
            errors.append(
                {
                    "chapter_id": "series-cover",
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                }
            )
        covers_written = series_covers_written + book_covers_written
        return {
            "reader_independent": True,
            "checked": checked,
            "updated": updated,
            "updated_paths": updated_paths,
            "covers_written": covers_written,
            "series_covers_written": series_covers_written,
            "book_covers_written": book_covers_written,
            "covers_unchanged": covers_unchanged,
            "errors": errors,
        }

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

    @staticmethod
    def _remove_empty_library_folders(
        root: Path, selected: list[str]
    ) -> dict[str, Any]:
        removed, skipped = [], []
        for name in selected:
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
            folders[:] = [name for name in folders if not name.startswith(".")]
            for name in names:
                if name.startswith(".") or Path(name).suffix.casefold() != ".cbz":
                    continue
                path = Path(parent) / name
                if path in tracked:
                    continue
                identity = self._archive_identity(path)
                if identity is not None:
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
        quarantine = self._stage_library_files(list(current), disposition=disposition)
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
        resolved = TankarrService._confined_regular_file(path, root)
        if resolved.suffix.lower() != ".cbz":
            raise UnsafeLibraryPath(f"Refusing non-CBZ library path: {path}")
        return resolved

    @staticmethod
    def _confined_artwork_sidecar(path: Path, root: Path) -> Path:
        resolved = TankarrService._confined_regular_file(path, root)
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

    def _stage_library_files(
        self, paths: list[Path], *, disposition: str = "delete"
    ) -> FileQuarantine:
        """Move a complete batch aside, rolling it back if any move fails."""

        if disposition not in {"delete", "retain"}:
            raise ValueError("Invalid deletion disposition")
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

        for _, staged in quarantine.moved:
            if staged.is_symlink() or (staged.exists() and not staged.is_file()):
                cleanup_errors.append(
                    f"Refusing unexpected quarantine entry type: {staged}"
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

    @staticmethod
    def _remove_empty_directories(parents: set[Path], root: Path) -> int:
        removed = 0
        for initial in sorted(parents, key=lambda path: len(path.parts), reverse=True):
            current = initial
            while current != root:
                try:
                    current.resolve(strict=False).relative_to(root)
                except ValueError as exc:
                    raise UnsafeLibraryPath(
                        f"Refusing directory cleanup outside library root: {current}"
                    ) from exc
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

    @staticmethod
    def _logical_chapter_count(chapters: list[dict[str, Any]]) -> int:
        return len(
            {
                (
                    str(chapter.get("volume") or ""),
                    str(chapter.get("chapter") or chapter["id"]),
                )
                for chapter in chapters
            }
        )

    @staticmethod
    def _latest_chapter(chapters: list[dict[str, Any]]) -> str | None:
        numbered: list[tuple[Decimal, str]] = []
        for chapter in chapters:
            raw = chapter.get("chapter")
            if raw is None:
                continue
            try:
                numbered.append((Decimal(str(raw)), str(raw)))
            except (InvalidOperation, ValueError):
                continue
        return max(numbered, default=(Decimal("-1"), ""))[1] or None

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
        install_atomically(staged, destination, expected_sha256=archive_sha256)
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
                        message=f"Unable to verify replacement path: {type(exc).__name__}: {exc}",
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
                        message=f"Unable to plan the library path: {type(exc).__name__}: {exc}"[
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
            await self.notifier.chapter_imported(manga, chapter)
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
            failure_detail = redact_secrets(f"{type(exc).__name__}: {exc}")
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
        await self.notifier.chapter_imported(manga, chapter)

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
