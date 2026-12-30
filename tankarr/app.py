from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import platform
import shutil
import sqlite3
import threading
import zipfile
import zlib
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from starlette.convertors import PathConvertor, register_url_convertor
from starlette.datastructures import Headers
from starlette.staticfiles import NotModifiedResponse

from tankarr import __version__, fastjson, series_unit
from tankarr.access import (
    OWNER_ID,
    AccessMiddleware,
    CurrentUser,
    scope_principal,
)
from tankarr.anilist_progress import register_anilist_progress_routes
from tankarr.api_keys import ApiKeyStore, register_api_key_routes
from tankarr.api_v1 import register_api_v1_routes
from tankarr.artwork_thumbnails import (
    ARTWORK_THUMBNAIL_VERSION,
    SUPPORTED_ARTWORK_THUMBNAIL_WIDTHS,
    ArtworkThumbnailCache,
)
from tankarr.artwork_urls import (
    artwork_cache_headers,
    normalized_artwork_sha256,
    series_artwork_url,
    volume_artwork_url,
)
from tankarr.assemble import register_assemble_routes
from tankarr.assembly_batch import BookAssemblyBatch, register_assembly_batch_routes
from tankarr.audit_actions import register_audit_routes
from tankarr.auth import (
    CALENDAR_FEED_PATH,
    RELEASE_PUSH_PATH,
    SESSION_COOKIE,
    AuthenticationManager,
    AuthenticationMiddleware,
    CrossOriginProtectionMiddleware,
    RestoreSafetyMiddleware,
    SecurityHeadersMiddleware,
    TooManyAttempts,
    client_address,
    ensure_login,
    too_many_attempts,
)
from tankarr.authors import AuthorRegistry
from tankarr.backups import ApplicationBackups, create_pre_migration_backup
from tankarr.catalogue import (
    CATALOGUE_PROVIDER,
    CATALOGUE_SOURCE,
    catalogue_card,
    catalogue_id,
    mark_title_state,
    parse_catalogue_id,
)
from tankarr.catalogue_add import CatalogueAdds
from tankarr.chapter_mapping import build_chapter_index, canonical_number
from tankarr.config import Settings, get_settings
from tankarr.content_limit import parameters_visible, visible_titles
from tankarr.database import (
    ActiveDownloadJobsError,
    AdoptedFileProtected,
    Database,
    ReleaseSourceOwned,
    local_series_identity,
)
from tankarr.discovery import register_discovery_routes
from tankarr.error_text import failure_text
from tankarr.failures import LibraryRootUnavailable, SourceUnreachable
from tankarr.grimmory import GrimmoryLibraryClient
from tankarr.http import async_client
from tankarr.import_lists import (
    AniListImportList,
    ImportListBusy,
    ImportListError,
    ImportListSkip,
)
from tankarr.importer import (
    LibraryImporter,
    TorrentImportAmbiguous,
)
from tankarr.index_audit import index_findings
from tankarr.internet_archive import InternetArchiveClient
from tankarr.komga import KomgaClient
from tankarr.languages import normalize_language_code
from tankarr.library_move import LibraryMoves
from tankarr.library_reader import ReaderIndependentLibrary
from tankarr.library_root_routes import register_library_root_routes
from tankarr.library_roots import LibraryRootError
from tankarr.library_snapshot import changed_inputs, manga_revisions
from tankarr.logs import (
    apply_log_level,
    log_directory,
    log_files,
    normalize_log_level,
    read_log,
    tail_log,
)
from tankarr.maintenance import MaintenanceWorker
from tankarr.memory import release_native_heap
from tankarr.metadata import build_metadata_sources
from tankarr.metadata.book_boundaries import BookBoundaryFetcher
from tankarr.metadata.comicvine import (
    ENGLISH_PUBLISHERS,
    name_and_year,
    name_key,
    names_adult_content,
    run_key,
    run_title,
)
from tankarr.metadata.service import MAX_ARTWORK_BYTES, MetadataService
from tankarr.metadata_audit import library_metadata_findings
from tankarr.metrics import CONTENT_TYPE as METRICS_CONTENT_TYPE
from tankarr.metrics import database_samples, render_metrics
from tankarr.models import (
    AddMangaRequest,
    AddManualMangaRequest,
    AddReleaseSourceRequest,
    AdoptRequest,
    ArtworkSelectionRequest,
    AuthorDisplayNameRequest,
    CancelJobsRequest,
    CatalogueMatchRequest,
    ChapterSearchRequest,
    DismissAlertRequest,
    DownloadRequest,
    EmptyLibraryFolderDeleteRequest,
    ImportListRetryRequest,
    ImportRequest,
    LibraryNamingApplyRequest,
    LibraryOrphanRecycleRequest,
    LoginRequest,
    MangaDeletionPreview,
    ManualImportRequest,
    MetadataCorrelationsRequest,
    MonitorChapterRequest,
    MonitorVolumeRequest,
    ReadOnlyJobRequest,
    ReadOnlyLibraryRootRequest,
    RenameMangaRequest,
    TorrentAdoptRequest,
    TorrentGrabRequest,
    TorrentImportRequest,
    UpdateMangaRequest,
)
from tankarr.monitor import ReleaseMonitor
from tankarr.monitoring import BACKLOG_MONITOR_MODES
from tankarr.native_reader import (
    NativeReaderLibrary,
    native_reader_link,
    register_native_reader_routes,
)
from tankarr.notification_outbox import NotificationOutbox
from tankarr.notify import CHANNEL_SETTINGS, Notifier
from tankarr.official_platforms import extensions_to_install, official_platforms_for
from tankarr.oidc import end_former_owners_keys, end_shared_keys, register_oidc_routes
from tankarr.opds import register_opds_routes
from tankarr.operations import register_operations_routes
from tankarr.operator_map import register_chapter_map_routes
from tankarr.personal_notification_routes import register_personal_notification_routes
from tankarr.providers import build_providers, replace_configurable_providers
from tankarr.providers.suwayomi import SuwayomiProvider, suwayomi_id_is_current
from tankarr.prowlarr import DISCARD_LIMIT, ProwlarrClient
from tankarr.qbittorrent import QBitTorrentClient, QBitTorrentError
from tankarr.quality_profile import QualityProfile
from tankarr.read_model_cache import (
    SnapshotValidators,
    cache_now,
    cache_time_revision,
    next_publication,
)
from tankarr.reader_app import register_reader_app_routes
from tankarr.reader_discovery import discover_reader as discover_local_reader
from tankarr.reader_scan import run_indexer
from tankarr.reader_text_index import ReaderText
from tankarr.reader_vision import ReaderVision, register_reader_vision_routes
from tankarr.readers import READER_LABELS, effective_reader_kind, resolve_reader_link
from tankarr.reading_lists import ReadingLists, register_reading_list_routes
from tankarr.readonly_catalogue import match_catalogue
from tankarr.readonly_libraries import (
    ReadOnlyLibraries,
    ReadOnlyLibraryBusy,
    ReadOnlyLibraryError,
)
from tankarr.recommendations import Recommendations, register_recommendation_routes
from tankarr.redaction import redact_secrets
from tankarr.release_calendar import calendar_entries, icalendar
from tankarr.release_push import PushedRelease, ReleasePush, ReleasePushBusy
from tankarr.release_slots import refresh_volume_releases, today_utc
from tankarr.release_sources import ReleaseSourceManager
from tankarr.request_notices import RequestNotices
from tankarr.request_routes import register_request_routes
from tankarr.requester_view import (
    RequesterLibrary,
    requester_reader_link,
    requester_series_payload,
)
from tankarr.requests import Requests, RequestStore
from tankarr.response_snapshots import ResponseSnapshots
from tankarr.route_policies import ROUTE_POLICIES
from tankarr.sabnzbd import SABnzbdClient, SABnzbdError
from tankarr.series_category import is_comic
from tankarr.series_summary import decorate_series_summary
from tankarr.series_units import load_series_units
from tankarr.service import (
    FutureMonitoringUnavailable,
    LibraryRenameError,
    LibraryUnavailable,
    OrphanReviewStale,
    RecoveryBlocked,
    SeriesRenameError,
    StaleMangaDeletionError,
    StaleVolumeDeletionError,
    TankarrService,
    UnsafeLibraryPath,
)
from tankarr.settings_store import (
    SECRET_PLACEHOLDER,
    SPINE_SOURCE_FLAGS,
    apply_setting_overrides,
    coerce_setting,
    load_metadata_secret_overrides,
    preview_settings,
    settings_view,
    update_settings,
)
from tankarr.source_alerts import challenged_source_names, source_outages
from tankarr.source_circuit import source_gate_key
from tankarr.source_ranking import official_hosts
from tankarr.status_snapshot import read_status_updates
from tankarr.stump import StumpLibraryClient
from tankarr.suwayomi_bootstrap import (
    FLARESOLVERR_EXTENSIONS,
    WEBVIEW_EXTENSIONS,
)
from tankarr.suwayomi_catalogue import (
    COMPACT_SETTING,
    apply_catalogue_pass,
    catalogue_failure_message,
    catalogue_limits,
    catalogue_pass_is_recent,
    compact_due,
    execute_h2,
    jdbc_base,
    run_while_stopped,
)
from tankarr.suwayomi_catalogue import (
    database_file as suwayomi_database_file,
)
from tankarr.suwayomi_runtime import (
    SuwayomiDeferred,
    SuwayomiRuntime,
    SuwayomiRuntimeBusy,
    SuwayomiRuntimeError,
    default_java_executable,
)
from tankarr.tasks import ScheduledTask, TaskBusy, TaskNotRunnable, TaskRegistry
from tankarr.torrents import (
    ORPHAN_SWEEP_INTERVAL_SECONDS,
    POLLABLE_STATUSES,
    TorrentManager,
)
from tankarr.translation_policy import source_mapping_language
from tankarr.translation_strip_audit import (
    StripScanStore,
    library_files,
    next_unscanned,
    scan_archive,
    store_path,
)
from tankarr.updates import UpdateChecker
from tankarr.url_base import UrlBaseMiddleware
from tankarr.user_routes import register_user_routes
from tankarr.users import UserStore
from tankarr.verified_books import register_verified_book_routes
from tankarr.volume_policy import POLICY_NAME as VOLUMES_ONLY_POLICY
from tankarr.worker import DownloadWorker


def _torrent_client_url(download: dict, settings: Settings) -> str | None:
    """A browser-reachable link to the download's client, if one is set.

    ``qbittorrent_url``/``sabnzbd_url`` are what Tankarr uses internally
    (often a Docker service name a browser cannot resolve); the public
    variants are the LAN address, configured separately under Settings.
    """

    if str(download.get("protocol") or "torrent") == "usenet":
        url = settings.sabnzbd_public_url
    else:
        url = settings.qbittorrent_public_url
    return url or None


def _torrent_review_reason(download: dict) -> str | None:
    """Why a download stopped for review: the two causes need two actions.

    OCR could not confirm the pages are English ("language"), or the release
    carries books whose volume/chapter cannot be derived ("content").
    Confirming the language does nothing for the latter — the numbering check
    runs first and would refuse the import again.
    """

    status = str(download.get("status") or "")
    evidence = download.get("language_evidence")
    language = isinstance(evidence, dict) and evidence.get("verdict") == "review"
    if status == "failed":
        # A refused import fails the job but keeps the payload for review,
        # unless the payload went to the recycle bin; only then is there
        # nothing left to confirm.
        if language and not evidence.get("payload_retirement_key"):
            return "language"
        return None
    if status != "review":
        return None
    return "language" if language else "content"


def _public_torrent_download(download: dict, settings: Settings) -> dict:
    """Hide server-side reacquisition data from operational API responses."""

    return {
        **{key: value for key, value in download.items() if key != "torrent_url"},
        "client_url": _torrent_client_url(download, settings),
        "review_reason": _torrent_review_reason(download),
    }


def _public_match_review(review: dict) -> dict:
    """Hide the resolved download reference a release review carries.

    A release review keeps ``download_ref`` in its stored payload so
    accepting it later can grab the same result; the browser must never
    see it, the same rule ``_public_torrent_download`` applies to a job.
    """

    payload = review.get("payload")
    if not isinstance(payload, dict) or "download_ref" not in payload:
        return review
    return {
        **review,
        "payload": {k: v for k, v in payload.items() if k != "download_ref"},
    }


logger = logging.getLogger(__name__)

# How long a finished system-status snapshot is reused. The request itself
# never runs the chapter scan, the metadata overview, or the job list.
STATUS_SNAPSHOT_SECONDS = 30.0
# An unchanged Library or Wanted body is written to its response snapshot at
# most this often; the snapshot on disk is only for first paint after restart.
SNAPSHOT_REWRITE_SECONDS = 6 * 3600.0
# A pass over the downloads that lasts longer is reported in System.
SLOW_IMPORT_PASS = timedelta(minutes=10)
READER_APP_REFRESH_SECONDS = 5.0
EMPTY_METADATA_COVERAGE: dict[str, int] = {
    "series_total": 0,
    "series_enriched": 0,
    "series_with_external_metadata": 0,
    "series_with_artwork": 0,
    "series_synced": 0,
    "series_errors": 0,
    "volumes_enriched": 0,
    "volumes_with_artwork": 0,
    "source_records": 0,
    "sync_errors": 0,
    "series_without_external_metadata": 0,
}


class PagePathConvertor(PathConvertor):
    """Any path that is not the API's or the catalogue's, so that an unknown one
    there is a 404."""

    regex = r"(?!(?:api|opds)(?:/|$)).*"


register_url_convertor("page", PagePathConvertor())


class VersionedStaticFiles(StaticFiles):
    """Serve Vite assets once, precompressed and immutable."""

    def file_response(
        self,
        full_path: str | Path,
        stat_result: object,
        scope: dict[str, Any],
        status_code: int = 200,
    ) -> Response:
        requested = Path(full_path)
        served = requested
        response_headers = {
            "Cache-Control": "public, max-age=31536000, immutable",
        }
        accepted = Headers(scope=scope).get("accept-encoding", "").casefold()
        compressed = Path(f"{requested}.gz")
        if "gzip" in accepted and compressed.is_file():
            served = compressed
            stat_result = compressed.stat()
            response_headers.update(
                {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
            )
        response = FileResponse(
            served,
            status_code=status_code,
            stat_result=stat_result,  # type: ignore[arg-type]
            media_type=mimetypes.guess_type(requested.name)[0],
            headers=response_headers,
        )
        request_headers = Headers(scope=scope)
        if self.is_not_modified(response.headers, request_headers):
            return NotModifiedResponse(response.headers)
        return response


def _metadata_api_message(error: httpx.HTTPStatusError) -> str:
    """The provider's own explanation, when it sends a JSON error body."""

    try:
        payload = error.response.json()
    except Exception:  # noqa: BLE001 - a body is a bonus, never a requirement
        return ""
    message = ""
    if isinstance(payload, dict):
        detail = payload.get("error")
        if isinstance(detail, dict):
            message = str(detail.get("message") or "")
        elif isinstance(detail, str):
            message = detail
        message = message or str(payload.get("message") or "")
    return f" — {message.strip()}" if message.strip() else ""


def _whole_number(value: object) -> int:
    """The whole number a label carries, or zero when it carries none."""

    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return 0
    return int(number) if number == int(number) and number > 0 else 0


def _tell_both_counts(
    decorated: dict, item: dict, metadata_data: dict | None, chapter_index: dict
) -> None:
    """Say the same work measured the other way, on the card and on the page.

    A shelf of 47 books also holds 455 chapters, and a run of 257 chapters
    makes 26 books: both places can say both instead of making the reader
    guess. The unit the series is already counted in is not counted again
    here — it is the very number the header shows, so a total typed by hand
    in Edit reads the same on every screen. Only the other unit is derived:
    from the books the map holds, or from what the catalogues agree on.
    """

    counts = decorated.get("library_count") or {}
    counted_in_books = str(counts.get("unit") or "chapter") != "chapter"
    shown_total = _whole_number(counts.get("total_count"))

    # Two counts can both be right — FLCL is two Japanese tankobon that Dark
    # Horse printed as one omnibus — so the derived book count takes whichever
    # is larger, unless an edition pins it.
    mapped_books = len(
        {
            str(slot.get("volume"))
            for slot in chapter_index.get("slots") or []
            if slot.get("volume")
        }
    )
    derived_books = _whole_number(item.get("edition_book_count")) or max(
        int(chapter_index.get("expected_volume_count") or 0), mapped_books
    )
    # The catalogues agree on how many chapters a work has even when nothing
    # has numbered its last one: A Drunken Dream is one book of ten chapters
    # that MangaBaka and Kitsu both count, and reading only the last chapter
    # seen left the card silent about it.
    derived_chapters = (
        _whole_number(chapter_index.get("read_chapter_count"))
        or _whole_number((metadata_data or {}).get("chapter_count"))
        or _whole_number(item.get("last_chapter"))
    )

    books_total = shown_total if counted_in_books else derived_books
    chapters_total = derived_chapters if counted_in_books else shown_total
    decorated["book_total_count"] = books_total or None
    decorated["chapter_total_count"] = chapters_total or None


def _recounted_comic(
    manga: dict[str, Any], unit: str, category: str | None
) -> dict[str, Any]:
    """The expected count of a comic that is switched from books to issues.

    A comic added by hand as fifteen books is fifteen issues. Nothing else can
    be converted: the issues of a comic do not say how many books hold them, nor
    the books of a manga how many chapters. There the count stays in its own
    unit and applies again when the series goes back to it.
    """

    count = manga.get("expected_count_override")
    if (
        count is None
        or unit != "chapters"
        or manga.get("expected_count_unit_override") == "chapter"
    ):
        return {}
    metadata = manga.get("metadata") or {}
    if not is_comic(
        {**manga, "category_override": category or manga.get("category_override")},
        {
            **metadata,
            "content_kind": metadata.get("content_kind")
            or (manga.get("manual_metadata") or {}).get("work_type"),
        },
    ):
        return {}
    return {
        "expected_count_override": int(count),
        "expected_count_unit_override": "chapter",
    }


#: How many comic runs Add New offers for one search.
MAX_COMIC_RUNS = 60
#: How many releases of each protocol Interactive Search keeps: the most a
#: search gives, so that a page of variant covers does not hide the issue.
SLOT_SEARCH_LIMIT = 75


def require_volume_number(volume: str) -> str:
    """Accept a short integer or decimal before any canonical-label parse."""

    text = str(volume or "").strip()
    if len(text) > 16 or not _ascii_decimal(text):
        raise HTTPException(
            status_code=400,
            detail="Volume must be a number of at most 16 characters",
        )
    return text


def _ascii_decimal(value: str) -> bool:
    if not value:
        return False
    whole, dot, fraction = value.partition(".")
    if not whole.isascii() or not whole.isdigit():
        return False
    if not dot:
        return True
    return (
        bool(fraction)
        and "." not in fraction
        and fraction.isascii()
        and fraction.isdigit()
    )


async def read_artwork_upload(request: Request) -> bytes:
    """Read one cover upload using the series cover limits."""

    content_type = (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    )
    if content_type and not (
        content_type.startswith("image/") or content_type == "application/octet-stream"
    ):
        raise HTTPException(
            status_code=415,
            detail="Upload a JPEG, PNG, WebP, GIF, or AVIF image",
        )
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_ARTWORK_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Cover image exceeds the 20 MiB safety limit",
                )
        except ValueError:
            pass
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_ARTWORK_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Cover image exceeds the 20 MiB safety limit",
            )
        content.extend(chunk)
    return bytes(content)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    settings.ensure_directories()
    # Two workers for the default executor. A larger pool keeps a glibc
    # arena per thread after the first library render, which is idle RAM on
    # a small host. The API pool stays separate so status is not queued
    # behind that render.
    blocking_executor = ThreadPoolExecutor(
        max_workers=2, thread_name_prefix="tankarr-blocking"
    )
    api_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tankarr-api")
    revision_executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="tankarr-api-revision"
    )

    async def run_api_blocking(
        function: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> Any:
        call = partial(function, *args, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(api_executor, call)

    async def run_revision(function: Callable[..., Any], /, *args: Any) -> Any:
        # A warm request must not queue behind two cold, CPU-heavy renders.
        return await asyncio.get_running_loop().run_in_executor(
            revision_executor, partial(function, *args)
        )

    async def snapshot_response(
        kind: str, payload: bytes, request: Request
    ) -> Response:
        """Serve a cached JSON snapshot: 304 when unchanged, else precompressed.

        Library, Wanted are rebuilt once per change and then
        served to every tab and poll. Their gzip form is kept next to the
        validator, so the middleware does not compress the same megabytes
        again on each request; the first request after a change compresses
        off the event loop.
        """

        etag = snapshot_validators.etag(kind, payload)
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        if len(payload) >= 1024 and "gzip" in request.headers.get(
            "accept-encoding", ""
        ):
            body = snapshot_validators.compressed_if_ready(kind, payload)
            if body is None:
                body = await run_api_blocking(
                    snapshot_validators.compressed, kind, payload
                )
            headers["Content-Encoding"] = "gzip"
            headers["Vary"] = "Accept-Encoding"
            return Response(
                content=body, media_type="application/json", headers=headers
            )
        return Response(content=payload, media_type="application/json", headers=headers)

    database = Database(settings.database_path)
    # Loading the secrets can already finish an interrupted settings change.
    database.refuse_newer_schema()
    load_metadata_secret_overrides(settings)
    reader_vision = ReaderVision(settings, database)
    reader_text = ReaderText(settings, database)
    database.initialize(before_migration=lambda: create_pre_migration_backup(settings))
    apply_setting_overrides(settings, database)
    ensure_login(settings)
    database.provider_priority = settings.provider_priority_order
    database.source_ranking = settings.source_ranking
    database.enforce_complete_volumes = settings.enforce_complete_volumes

    def retire_stale_suwayomi_identities() -> None:
        if not settings.suwayomi_enabled:
            return
        token = settings.suwayomi_instance_token
        retired = database.retire_stale_provider_identities(
            "suwayomi", lambda value: suwayomi_id_is_current(value, token)
        )
        if any(retired.values()):
            logger.info(
                "Retired Suwayomi identities from a previous instance: %s", retired
            )

    retire_stale_suwayomi_identities()
    providers = build_providers(settings)

    def suwayomi_source_blocked(url: str, name: str) -> bool:
        return (
            database.source_retry_at(source_gate_key("suwayomi", url, name))
            > datetime.now(UTC).timestamp()
        )

    def bind_suwayomi_hooks() -> None:
        current = providers.get("suwayomi")
        if isinstance(current, SuwayomiProvider):
            current.catalogue_touch = database.touch_suwayomi_manga
            current.source_blocked = suwayomi_source_blocked
            # Assigned once the runtime exists. The first call during startup
            # is before that, and external mode never starts a local JVM.
            current.ensure_runtime = (
                suwayomi_runtime.retain if settings.suwayomi_managed else None
            )
        if settings.suwayomi_managed:
            # The monitor is automatic: it waits out the minimum off time.
            # Downloads and searches call retain() themselves and start now.
            monitor.suwayomi_session = lambda: suwayomi_runtime.retain(automatic=True)

    retired_providers = []
    provider_reload_lock = asyncio.Lock()
    provider = providers.get("suwayomi") or providers["local"]
    komga_links = KomgaClient(settings)

    def managed_library_reader():
        """The reader Tankarr keeps in sync with the library, if any.

        Komga is mirrored through its own settings; Stump and Grimmory are
        driven through the generic reader settings; every other reader scans
        on its own.
        """

        kind = effective_reader_kind(settings)
        if kind == "tankarr":
            return NativeReaderLibrary()
        if settings.komga_link_enabled:
            return komga_links
        if kind == "stump":
            stump = StumpLibraryClient(settings)
            if stump.configured:
                return stump
        if kind == "grimmory":
            grimmory = GrimmoryLibraryClient(settings)
            if grimmory.configured:
                return grimmory
        return ReaderIndependentLibrary()

    def managed_metadata_reader(reader):
        if callable(getattr(reader, "catalogue_for_paths", None)) and callable(
            getattr(reader, "apply_catalogue_metadata", None)
        ):
            return reader
        return None

    library_reader = managed_library_reader()
    service = TankarrService(settings, database, providers, library_reader)
    metadata = MetadataService(
        settings,
        database,
        managed_metadata_reader(library_reader),
        providers,
        build_metadata_sources(settings),
        library_publisher=service.publish_metadata_to_library,
        origin_refresher=service.refresh_metadata,
        canonical_title_publisher=service.apply_metadata_title,
        boundary_fetcher=BookBoundaryFetcher(settings),
        notifier=service.notifier,
    )
    catalogue_metadata = next(
        source
        for source in metadata.sources
        if getattr(source, "name", "") == CATALOGUE_SOURCE
    )
    authors = AuthorRegistry(settings, database, catalogue_metadata)
    artwork_thumbnails = ArtworkThumbnailCache(
        settings.data_dir / "metadata" / "thumbnails"
    )
    service.import_artwork = metadata.require_import_artwork
    service.set_komga_refresh_post_scan(lambda: metadata.sync_all_to_komga(force=False))
    worker = DownloadWorker(database, service)
    release_sources = ReleaseSourceManager(
        database,
        providers,
        translation_enabled=lambda: settings.translation_enabled,
    )
    from tankarr.translation import TranslationManager

    translations = TranslationManager(settings, database, service, release_sources)
    monitor = ReleaseMonitor(
        settings, database, service, worker, release_sources=release_sources
    )
    monitor.translations = translations
    importer = LibraryImporter(settings, database, service)
    readonly_libraries = ReadOnlyLibraries(settings, database, service)
    backups = ApplicationBackups(settings)
    maintenance = MaintenanceWorker(
        settings,
        database,
        service,
        backups,
        import_running=lambda: bool(importer.state.get("running")),
        ready=lambda: bool(worker.status()["running"]),
    )
    discovery_tasks: set[asyncio.Task] = set()
    author_refresh_pending: set[str] = set()

    def schedule_author_refresh(author_ids: list[str]) -> None:
        if settings.restored_safe_mode:
            return
        pending = sorted(set(author_ids) - author_refresh_pending)
        if not pending:
            return
        author_refresh_pending.update(pending)

        async def run() -> None:
            for author_id in pending:
                try:
                    await authors.refresh(author_id)
                except Exception:  # noqa: BLE001 - the periodic loop retries it
                    logger.warning(
                        "Add-time MangaBaka author refresh failed for %s",
                        author_id,
                        exc_info=True,
                    )

        task = asyncio.create_task(run(), name="tankarr-add-author-refresh")
        discovery_tasks.add(task)

        def completed(done: asyncio.Task) -> None:
            author_refresh_pending.difference_update(pending)
            discovery_tasks.discard(done)

        task.add_done_callback(completed)

    async def discover_new_series(
        manga_id: str,
        *,
        monitor_new: bool,
        queue_backlog: bool,
        catalogue_id: str | None = None,
    ) -> None:
        """Correlate a newly added series with every other provider right away.

        The Wanted cycle repeats the same discovery on its own schedule; doing
        it at add time only removes the initial single-source window. The
        catalogue identity is pinned first, so that enrichment chains MU and
        AniList by ID and the chapter map exists before any source is searched.
        That is slow, so none of this runs on the request path.

        Raises ``SourceUnreachable`` when the catalogue is down, before
        anything else is done: without its record there is nothing to search.
        """

        if catalogue_id is not None:
            try:
                await metadata.update_manual_correlations(
                    manga_id, {CATALOGUE_SOURCE: catalogue_id}
                )
            except SourceUnreachable:
                raise
            except LibraryRootUnavailable as exc:
                logging.getLogger(__name__).info(
                    "Catalogue details of %s are not in its files yet: %s",
                    manga_id,
                    exc,
                )
            except Exception:  # noqa: BLE001 - enrichment retries on its own
                logging.getLogger(__name__).warning(
                    "Catalogue identity pin failed for %s", manga_id, exc_info=True
                )
        try:
            await ensure_official_extensions(manga_id)
        except Exception:  # noqa: BLE001 - discovery still runs
            logging.getLogger(__name__).debug(
                "official extension install failed for %s", manga_id, exc_info=True
            )
        try:
            await release_sources.discover_and_refresh(
                manga_id, monitor_new=monitor_new
            )
            if queue_backlog:
                await monitor.queue_missing(manga_id)
        except Exception:  # noqa: BLE001 - per-source states are persisted
            logging.getLogger(__name__).warning(
                "Add-time release source discovery failed for %s",
                manga_id,
                exc_info=True,
            )
            return
        if not queue_backlog:
            return
        try:
            # What the sources do not list is asked of the indexers and
            # the archives now, not at the next six-hourly Wanted pass.
            await monitor.search_wanted_series(manga_id, trigger="add")
        except Exception:  # noqa: BLE001 - the Wanted pass repeats it
            logging.getLogger(__name__).warning(
                "Add-time Wanted search failed for %s", manga_id, exc_info=True
            )

    def schedule_release_source_discovery(
        manga_id: str, *, monitor_new: bool, queue_backlog: bool
    ) -> None:
        task = asyncio.create_task(
            discover_new_series(
                manga_id, monitor_new=monitor_new, queue_backlog=queue_backlog
            ),
            name=f"tankarr-add-discovery-{manga_id}",
        )
        discovery_tasks.add(task)
        task.add_done_callback(discovery_tasks.discard)

    prowlarr = ProwlarrClient(settings)
    internet_archive = InternetArchiveClient(settings)
    qbittorrent = QBitTorrentClient(settings)
    sabnzbd = SABnzbdClient(settings)
    suwayomi_runtime = SuwayomiRuntime(
        settings.suwayomi_runtime_dir,
        heap_mb=settings.suwayomi_managed_heap_mb,
        credentials=settings.suwayomi_managed_credentials,
        extension_store=settings.suwayomi_extension_store or None,
        java_executable=default_java_executable(),
    )
    suwayomi_runtime.configure_idle(settings.suwayomi_idle_shutdown_minutes)
    suwayomi_runtime.needed_within = monitor.seconds_until_suwayomi
    bind_suwayomi_hooks()

    suwayomi_maintenance: dict[str, Any] = {"last_run_at": None, "result": None}

    def _publish_catalogue_status() -> None:
        monitor.suwayomi_catalogue_status = {
            "cleanup": suwayomi_maintenance.get("catalogue"),
            "compact": suwayomi_maintenance.get("compact"),
        }

    # Everything slow on the System page (chapter counts, metadata coverage,
    # job totals, alert rows, release sources) is computed here. The request
    # serves the last snapshot, including the first one after startup, which
    # is zeroes until this thread finishes.
    status_snapshot: dict[str, Any] = {
        "ready": False,
        "manga": {"series": 0, "monitored": 0},
        "chapters": {"chapters": 0, "downloaded": 0},
        "jobs": {"jobs": 0, "failed": 0},
        "coverage": dict(EMPTY_METADATA_COVERAGE),
        "alert_rows": [],
        "release_sources": [],
    }
    status_snapshot_lock = threading.Lock()
    status_snapshot_stop = threading.Event()
    status_snapshot_threads: list[threading.Thread] = []

    status_snapshot_revisions: dict[str, int] = {}

    def _refresh_status_snapshot() -> None:
        revisions, updates = read_status_updates(database, status_snapshot_revisions)
        with status_snapshot_lock:
            status_snapshot.update(updates)
            status_snapshot_revisions.update(revisions)
            status_snapshot["ready"] = True

    def _status_snapshot_loop() -> None:
        while not status_snapshot_stop.is_set():
            try:
                _refresh_status_snapshot()
                pause = STATUS_SNAPSHOT_SECONDS
            except Exception:
                logger.warning("System status snapshot failed", exc_info=True)
                pause = min(5.0, STATUS_SNAPSHOT_SECONDS)
            if status_snapshot_stop.wait(pause):
                return

    def start_status_snapshot() -> None:
        if status_snapshot_stop.is_set() or status_snapshot_threads:
            return
        thread = threading.Thread(
            target=_status_snapshot_loop,
            name="tankarr-status-snapshot",
            daemon=True,
        )
        status_snapshot_threads.append(thread)
        thread.start()

    def status_snapshot_view() -> dict[str, Any]:
        with status_snapshot_lock:
            return {
                "ready": bool(status_snapshot["ready"]),
                "manga": dict(status_snapshot["manga"]),
                "chapters": dict(status_snapshot["chapters"]),
                "jobs": dict(status_snapshot["jobs"]),
                "coverage": dict(status_snapshot["coverage"]),
                "alert_rows": list(status_snapshot["alert_rows"]),
                "release_sources": list(status_snapshot["release_sources"]),
            }

    def cached_metadata_status() -> dict[str, Any]:
        if not hasattr(metadata, "status"):
            return {}
        return metadata.status(coverage=status_snapshot_view()["coverage"])

    async def maintain_managed_suwayomi(*, force: bool = False) -> dict[str, Any]:
        """Daily: report a newer server release, install it only when
        automatic updates are on (or the operator asked, ``force``), then
        update the installed extensions. The JVM restart waits for an idle
        queue. A release that failed its health check is only retried by
        the operator."""

        if not settings.suwayomi_managed or not suwayomi_runtime.installed():
            return {"skipped": "not managed"}
        result: dict[str, Any] = {}
        try:
            check = await suwayomi_runtime.check_update()
            result["server"] = check
            busy = any(
                job["status"] in {"running", "downloading", "packaging", "importing"}
                for job in database.list_jobs(
                    statuses=("running", "downloading", "packaging", "importing"),
                    limit=1,
                )
            )
            wanted = force or settings.suwayomi_auto_update
            failed = suwayomi_runtime.update_failed_before(check["latest"])
            if (
                check.get("update_available")
                and wanted
                and (force or not (busy or failed))
            ):
                await suwayomi_runtime.install(channel="latest")
                await suwayomi_runtime.wait_ready()
                result["server"]["updated_to"] = check["latest"]
            elif check.get("update_available") and not wanted:
                result["server"]["held"] = "automatic server updates are off"
            elif check.get("update_available") and failed:
                result["server"]["held"] = "this release failed its health check"
            elif check.get("update_available"):
                result["server"]["deferred"] = "downloads in progress"
            try:
                async with suwayomi_runtime.retain(automatic=not force):
                    if force or await suwayomi_runtime.wait_ready(timeout=30):
                        result[
                            "extensions_updated"
                        ] = await suwayomi_runtime.update_installed_extensions()
                        result[
                            "catalogue_installed"
                        ] = await install_language_catalogue()
            except SuwayomiDeferred:
                result["extensions_updated"] = "deferred"
            result["challenged_sources"] = challenged_sources()
        except Exception as exc:  # noqa: BLE001 - maintenance is best effort
            result["error"] = failure_text(exc)[:300]
        suwayomi_maintenance["last_run_at"] = datetime.now(UTC).isoformat(
            timespec="seconds"
        )
        suwayomi_maintenance["result"] = result
        if not result.get("error"):
            result["catalogue_compact"] = await compact_managed_suwayomi_catalogue()
        return result

    def suwayomi_work_busy() -> str | None:
        """Why the managed server must be left alone, or None when it is idle."""

        if suwayomi_runtime.updating:
            return "update"
        if any(
            job["status"] in {"running", "downloading", "packaging", "importing"}
            for job in database.list_jobs(
                statuses=("running", "downloading", "packaging", "importing"),
                limit=1,
            )
        ):
            return "downloads"
        if getattr(monitor, "suwayomi_batch_active", False):
            return "monitor"
        if suwayomi_runtime.in_use:
            return "in use"
        wanted = monitor.status().get("wanted_search") or {}
        if wanted.get("running"):
            return "wanted"
        return None

    async def compact_managed_suwayomi_catalogue() -> dict[str, Any]:
        """SHUTDOWN COMPACT when the file is large and has grown since last time."""

        result = await _compact_managed_suwayomi_catalogue()
        suwayomi_maintenance["compact"] = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "result": result,
        }
        _publish_catalogue_status()
        return result

    async def _compact_managed_suwayomi_catalogue() -> dict[str, Any]:
        if not settings.suwayomi_catalogue_compact or not settings.suwayomi_managed:
            return {"skipped": "disabled"}
        path = suwayomi_runtime.database_path
        if not path.is_file():
            return {"skipped": "no database"}
        size = path.stat().st_size
        stored = database.get_setting(COMPACT_SETTING)
        previous = int(stored) if stored and stored.isdigit() else None
        if not compact_due(size, previous):
            return {"skipped": "not due", "bytes": size}
        busy = suwayomi_work_busy()
        if busy:
            return {"deferred": busy, "bytes": size}
        installed = suwayomi_runtime.installed()
        if not installed:
            return {"skipped": "not installed"}
        _pass_budget, _round_timeout, compact_timeout = catalogue_limits(size)

        def compact() -> dict[str, Any]:
            execute_h2(
                suwayomi_runtime.java_executable,
                installed["path"],
                jdbc_base(path),
                ["SHUTDOWN COMPACT;"],
                compact_timeout,
            )
            new_size = path.stat().st_size if path.is_file() else 0
            database.save_setting(COMPACT_SETTING, str(new_size))
            return {"compacted": True, "bytes": new_size, "before_bytes": size}

        try:
            return await run_while_stopped(
                suwayomi_runtime,
                lambda: asyncio.to_thread(compact),
                restart=_restart_after_catalogue_maintenance(),
            )
        except Exception as exc:  # noqa: BLE001 - the server is restarted either way
            logger.warning("Suwayomi catalogue compact failed: %s", exc)
            return {"error": failure_text(exc)[:300], "bytes": size}

    async def maintain_suwayomi_catalogue() -> dict[str, Any]:
        """Delete Suwayomi rows Tankarr does not need, in small offline batches."""

        if (
            settings.suwayomi_catalogue_cleanup_enabled
            and settings.suwayomi_managed
            and catalogue_pass_is_recent(
                suwayomi_maintenance.get("catalogue"),
                now=datetime.now(UTC),
                interval_seconds=(
                    settings.suwayomi_catalogue_cleanup_interval_hours * 3600
                ),
            )
        ):
            # Leave the stored timestamp alone: this was not a new pass.
            return {"skipped": "recent"}
        if not settings.suwayomi_catalogue_cleanup_enabled:
            result: dict[str, Any] = {"skipped": "disabled"}
        elif not settings.suwayomi_managed:
            result = {"skipped": "external"}
        elif not suwayomi_runtime.installed():
            result = {"skipped": "not installed"}
        else:
            path = suwayomi_database_file(suwayomi_runtime.home)
            if not path.is_file():
                result = {"skipped": "no database"}
            else:
                busy = suwayomi_work_busy()
                if busy:
                    result = {"deferred": busy}
                else:
                    installed = suwayomi_runtime.installed()
                    assert installed is not None

                    def cleanup_sync() -> dict[str, Any]:
                        protected = database.suwayomi_catalogue_keep_ids(
                            instance_token=settings.suwayomi_instance_token,
                            max_age_hours=settings.suwayomi_catalogue_max_age_hours,
                        )

                        def execute(statements, timeout):
                            return execute_h2(
                                suwayomi_runtime.java_executable,
                                installed["path"],
                                jdbc_base(path),
                                statements,
                                timeout,
                            )

                        outcome = apply_catalogue_pass(
                            database_file=path,
                            protected_ids=protected,
                            max_age_hours=settings.suwayomi_catalogue_max_age_hours,
                            execute=execute,
                        )
                        if outcome.get("compacted") and path.is_file():
                            database.save_setting(
                                COMPACT_SETTING, str(path.stat().st_size)
                            )
                        return outcome

                    try:
                        result = await run_while_stopped(
                            suwayomi_runtime,
                            lambda: asyncio.to_thread(cleanup_sync),
                            restart=_restart_after_catalogue_maintenance(),
                        )
                    except Exception as exc:  # noqa: BLE001 - leave the server running
                        logger.warning("Suwayomi catalogue cleanup failed: %s", exc)
                        result = {"error": failure_text(exc)[:300]}
        suwayomi_maintenance["catalogue"] = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "result": result,
        }
        _publish_catalogue_status()
        return result

    def _restart_after_catalogue_maintenance() -> bool | None:
        """Leave Suwayomi stopped when idle shutdown is on and nobody is waiting.

        ``None`` restores the previous rule: start again only if it was running.
        A retain that arrived during the SQL still starts the server; that
        check lives in ``run_while_stopped``.
        """

        if settings.suwayomi_idle_shutdown_minutes <= 0:
            return None
        if suwayomi_runtime.in_use:
            return True
        return False

    async def after_monitor_suwayomi_batch() -> None:
        """Clean once the monitor has released Suwayomi.

        The batch flag is already clear, so this is the window idle shutdown
        and the catalogue pass both need. A pass younger than the cleanup
        interval does nothing, and daily extension updates are not repeated
        here.
        """

        if not settings.suwayomi_managed:
            return
        await maintain_suwayomi_catalogue()
        # Growth alone is not a reason to launch another JVM after every
        # refresh. Daily maintenance owns standalone compaction; a cleanup
        # that actually deletes rows still compacts as part of that pass.

    async def during_monitor_suwayomi_hold() -> None:
        """Fetch covers that metadata skipped, while this cycle holds Suwayomi."""

        await metadata.refresh_deferred_suwayomi_covers()

    monitor.after_suwayomi_batch = after_monitor_suwayomi_batch
    monitor.during_suwayomi_hold = during_monitor_suwayomi_hold

    def challenged_sources(
        release_sources: list[dict[str, Any]] | None = None,
    ) -> list[str]:
        """Sources that answered with an anti-bot challenge.

        The managed runtime has no bypass: a Chromium solver does not fit
        this host, and of the English catalogue measured on this network only
        a couple of sources are gated this way. They are reported so the
        operator knows why those sources never return anything, and the
        perennial ranking sinks them on its own. A disabled mapping or one
        old error does not keep the notice up.
        """

        mappings = (
            release_sources
            if release_sources is not None
            else database.list_all_release_sources()
        )
        return challenged_source_names(
            mappings, probes=list(suwayomi_runtime.challenged_sources)
        )

    async def suwayomi_maintenance_loop() -> None:
        await asyncio.sleep(600)  # let startup settle
        await refresh_installed_sources(force=True)
        await install_language_catalogue()
        next_server = 0.0
        next_catalogue = 0.0
        while True:
            now = monotonic()
            wait = min(next_server, next_catalogue) - now
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            now = monotonic()
            if now >= next_server:
                await maintain_managed_suwayomi()
                next_server = monotonic() + 24 * 3600
            if now >= next_catalogue:
                outcome = await maintain_suwayomi_catalogue()
                pause = (
                    15 * 60
                    if outcome.get("deferred")
                    else settings.suwayomi_catalogue_cleanup_interval_hours * 3600
                )
                next_catalogue = monotonic() + pause

    async def start_managed_suwayomi() -> None:
        try:
            await suwayomi_runtime.start()
            if await suwayomi_runtime.wait_ready():
                logger.info("Managed Suwayomi is ready at %s", suwayomi_runtime.url)
            else:
                logger.warning(
                    "Managed Suwayomi did not become ready: %s",
                    suwayomi_runtime.status().get("last_error"),
                )
        except Exception as exc:  # noqa: BLE001 - the runtime reports itself
            logger.error("Managed Suwayomi failed to start: %s", exc)

    torrents = TorrentManager(
        database,
        service,
        importer,
        metadata,
        prowlarr,
        qbittorrent,
        sabnzbd=sabnzbd,
        internet_archive=internet_archive,
    )
    monitor.torrents = torrents  # automatic volume search in the Wanted cycle
    from tankarr.feed_sync import FeedSync

    feed_sync = FeedSync(database, monitor, torrents, prowlarr)
    release_push = ReleasePush(feed_sync)
    from tankarr.failed_retry import FailedRetry

    failed_retry = FailedRetry(database, monitor)
    from tankarr.pending_releases import PendingReleases

    pending_releases = PendingReleases(database, monitor, torrents)
    torrents.pending = pending_releases
    from tankarr.translation_acquisition import TranslationAcquisition

    translations.acquisition = TranslationAcquisition(translations, torrents)
    torrents.translations = translations.acquisition
    users = UserStore(database)
    if users.name_taken(settings.auth_username):
        logger.warning(
            "The first administrator has the same user name as an added user. Both "
            "can sign in, but if their passwords are the same too, it is always as "
            "the added user. Change the name under Settings > Security, or "
            "TANKARR_AUTH_USERNAME"
        )
    authentication = AuthenticationManager(settings, users)
    api_keys = ApiKeyStore(database, users, authentication)
    authentication.limited_credentials.append(api_keys.principal)
    authentication.api_key()
    updates = UpdateChecker(__version__, enabled=settings.update_check_enabled)
    snapshot_validators = SnapshotValidators()
    started_at = datetime.now(UTC).isoformat()

    def attach_series_artwork(item: dict, enriched: dict | None) -> dict | None:
        raw_metadata = (
            enriched.get("data") if enriched is not None else item.get("metadata")
        )
        metadata_data = dict(raw_metadata) if isinstance(raw_metadata, dict) else None
        digest = normalized_artwork_sha256(
            enriched.get("artwork_sha256") if enriched is not None else None
        )
        if enriched is not None and enriched.get("artwork_path"):
            artwork_url = series_artwork_url(str(item["id"]), digest)
        else:
            artwork_url = (
                str(metadata_data.get("cover_url"))
                if metadata_data and metadata_data.get("cover_url")
                else item.get("cover_url")
            )
        if metadata_data is not None:
            metadata_data["cover_url"] = artwork_url
            item["metadata"] = metadata_data
        item["artwork_url"] = artwork_url
        item["artwork_sha256"] = digest
        return metadata_data

    def attach_volume_artwork(manga_id: str, record: dict) -> dict:
        decorated = dict(record)
        raw_data = decorated.get("data")
        data = dict(raw_data) if isinstance(raw_data, dict) else {}
        digest = normalized_artwork_sha256(decorated.get("artwork_sha256"))
        if decorated.get("artwork_path"):
            artwork_url = volume_artwork_url(
                manga_id, str(decorated["volume_key"]), digest
            )
        else:
            artwork_url = data.get("cover_url")
        data["cover_url"] = artwork_url
        decorated["data"] = data
        decorated["artwork_url"] = artwork_url
        decorated["artwork_sha256"] = digest
        return decorated

    installed_sources_cache: dict[str, Any] = {"at": 0.0, "sources": []}

    def _unit_context(manga_id: str) -> dict[str, Any]:
        return {
            "preferred": getattr(settings, "preferred_unit", "volumes"),
            "indexer_volumes": database.list_indexer_volumes(manga_id),
            "unobtainable_volumes": database.unobtainable_indexer_volumes(manga_id),
            "pending_volumes": database.pending_book_volumes([manga_id]).get(
                manga_id, set()
            ),
        }

    series_unit.unit_context = _unit_context

    async def refresh_installed_sources(*, force: bool = False) -> list[dict[str, Any]]:
        """Suwayomi sources with their home URLs, refreshed hourly."""

        import time as _time

        now = _time.monotonic()
        if (
            not force
            and installed_sources_cache["sources"]
            and now - installed_sources_cache["at"] < 3600
        ):
            return installed_sources_cache["sources"]
        if not settings.suwayomi_managed:
            return installed_sources_cache["sources"]
        try:
            async with suwayomi_runtime.retain(automatic=True):
                await _refresh_installed_sources_now(now)
        except Exception:  # noqa: BLE001 - keep the previous snapshot
            pass
        return installed_sources_cache["sources"]

    async def _refresh_installed_sources_now(now: float) -> None:
        try:
            previous = {
                f"suwayomi:{source['id']}".casefold()
                for source in installed_sources_cache["sources"]
                if source.get("id")
            }
            installed_sources_cache["sources"] = await suwayomi_runtime.list_sources()
            installed_sources_cache["at"] = now
            current = {
                f"suwayomi:{source['id']}".casefold()
                for source in installed_sources_cache["sources"]
                if source.get("id")
            }
            # A source that is gone must not keep offering releases: they
            # would be chosen and fail one by one. A list that shrank by more
            # than an uninstall or two is a runtime mid-restart, not a
            # removal, and is left alone.
            if current and (not previous or len(current) >= len(previous) - 2):
                retired = database.retire_uninstalled_sources(current)
                if retired["releases"] or retired["mappings"]:
                    logger.info(
                        "Retired %s releases and %s mappings of uninstalled sources",
                        retired["releases"],
                        retired["mappings"],
                    )
            # An unmaintained extension is the last choice everywhere: it can
            # still be the only place a work is published, and it stays a
            # valid reference for counts and dates, but a maintained source
            # is always tried first for downloads.
            database.deprioritised_sources = frozenset(
                f"suwayomi:{source['id']}".casefold()
                for source in installed_sources_cache["sources"]
                if source.get("obsolete") and source.get("id")
            )
        except Exception:  # noqa: BLE001 - keep the previous snapshot
            pass

    async def ensure_official_extensions(manga_id: str) -> list[str]:
        """Install the free official platforms' extensions for a work."""

        if not (settings.suwayomi_managed and settings.suwayomi_auto_install_official):
            return []
        try:
            async with suwayomi_runtime.retain(automatic=True):
                return await _ensure_official_extensions(manga_id)
        except SuwayomiRuntimeError:
            return []

    async def _ensure_official_extensions(manga_id: str) -> list[str]:
        manga = database.get_manga(manga_id)
        metadata_row = database.get_series_metadata(manga_id)
        sources = await refresh_installed_sources()
        platforms = official_platforms_for(
            manga, (metadata_row or {}).get("data") or {}, installed_sources=sources
        )
        installed: list[str] = []
        for pkg_name in extensions_to_install(platforms):
            try:
                await suwayomi_runtime.set_extension(pkg_name, installed=True)
                installed.append(pkg_name)
            except Exception:  # noqa: BLE001 - the catalogue may lack it
                logging.getLogger(__name__).info(
                    "Could not install %s for %s", pkg_name, manga_id, exc_info=True
                )
        if installed:
            await refresh_installed_sources(force=True)
        return installed

    async def install_language_catalogue() -> list[str]:
        """Install every safe store extension for the enabled languages.

        Tankarr does not curate membership: the perennial health ranking
        orders sources by their measured failures and download speed, so
        the catalogue can be broad. What stays out cannot work here at all:
        NSFW, the WebView-dependent ones, and the Cloudflare-gated ones -
        this host has no bypass to offer them. Unmaintained extensions are
        never uninstalled: the runtime's obsolete flag and their own failures
        rank them last.
        """

        if not settings.suwayomi_managed:
            return []
        if settings.suwayomi_source_id_set:
            # The operator picked the sources by hand (or a measured run did).
            # Re-installing the whole store on every start would undo that
            # choice and pay its memory cost again, so a chosen catalogue is
            # left exactly as it is.
            return []
        excluded = set(WEBVIEW_EXTENSIONS) | set(FLARESOLVERR_EXTENSIONS)
        try:
            async with suwayomi_runtime.retain(automatic=True):
                # Library languages only: translation widens discovery
                # (translation_discovery_language_codes), never extensions.
                installed = await suwayomi_runtime.install_catalogue(
                    settings.search_language_codes, exclude=excluded
                )
        except SuwayomiDeferred:
            return []
        except Exception as exc:  # noqa: BLE001 - retried on the next pass
            logger.info("Suwayomi catalogue install failed: %s", exc)
            return []
        if installed:
            logger.info(
                "Installed %s new extensions for languages %s",
                len(installed),
                ", ".join(settings.search_language_codes),
            )
            await refresh_installed_sources(force=True)
            await seed_source_standings(set(installed))
        return installed

    async def seed_source_standings(pkg_names: set[str]) -> None:
        """First standings for sources that just joined the catalogue.

        A quick probe records one success or failure per new source, so a
        newcomer enters the perennial ranking with a measured position
        instead of a blank one.
        """

        sources = [
            source
            for source in installed_sources_cache["sources"]
            if source.get("pkg_name") in pkg_names
        ]
        if not sources:
            return
        try:
            results = await suwayomi_runtime.test_sources(
                sources,
                language=settings.default_language,
                timeout=float(settings.suwayomi_search_timeout_seconds),
            )
        except Exception:  # noqa: BLE001 - seeding is best effort
            logger.info("Standings seeding failed", exc_info=True)
            return
        for item in results:
            database.record_source_health(
                f"suwayomi:{item['id']}",
                ok=item["verdict"] != "unreachable",
                reason=str(item.get("error") or ""),
            )

    monitor.before_discovery = ensure_official_extensions

    def missing_index_volumes(manga_id: str) -> list[str]:
        """Books on disk without a chapter index, per the index audit."""
        for finding in index_findings(database, manga_id).get(manga_id, []):
            if finding.get("code") == "missing_chapter_index":
                return [str(number) for number in finding.get("book_numbers") or []]
        return []

    def decorate_manga(item: dict) -> dict:
        item["author_entities"] = database.list_manga_authors(str(item["id"]))
        enriched = database.get_series_metadata(str(item["id"]))
        metadata_data = attach_series_artwork(item, enriched)
        item["official_platforms"] = [
            platform
            for platform in official_platforms_for(
                item,
                (enriched or {}).get("data") or {},  # the API copy hides official_links
                installed_sources=installed_sources_cache["sources"],
                release_sources=item.get("release_sources")
                or database.list_release_sources(str(item["id"])),
            )
            if platform["free"]
        ]
        if enriched is not None:
            item["metadata_last_enriched_at"] = enriched["last_enriched_at"]
        overrides = database.list_volume_monitor_overrides(str(item["id"]))
        item["volume_monitor_overrides"] = overrides
        item["publication_signals"] = database.publication_signals(str(item["id"]))
        override_map = {entry["volume_key"]: entry["state"] for entry in overrides}
        chapter_index = item.get("chapter_index") or build_chapter_index(
            item,
            metadata_data,
            item.get("chapters")
            or database.list_chapters(str(item["id"]), item["preferred_language"]),
            override_map,
            chapter_map=database.chapter_map(str(item["id"])),
        )
        decorated = decorate_series_summary(
            item,
            metadata_data,
            chapter_index,
            missing_index_volumes=missing_index_volumes(str(item["id"])),
        )
        _tell_both_counts(decorated, item, metadata_data, chapter_index)
        return decorated

    library_metadata_fields = frozenset(
        {
            "alternate_titles",
            "authors",
            "collected",
            "content_kind",
            "cover_url",
            "creator_links",
            "display_title",
            "editions",
            "status",
            "title",
            "year",
        }
    )
    response_snapshots = ResponseSnapshots(
        settings.data_dir / "cache" / "responses",
        settings.database_path,
        scope=json.dumps(
            [str(settings.library_dir.resolve()), settings.preferred_unit]
        ),
    )
    saved_library = response_snapshots.load("library")
    library_cache: dict[str, Any] = {
        "revision": None,
        "payload": saved_library.get("payload"),
        "refresh_task": None,
    }
    library_cache_lock = asyncio.Lock()
    library_cards: dict[str, dict[str, Any]] = {}
    # The last body render_library_payload built, the series order it joined
    # and when it was last written to the response snapshot.
    library_render: dict[str, Any] = {"order": None, "payload": None, "saved_at": 0.0}

    def snapshot_due(render: dict[str, Any]) -> bool:
        """An unchanged body is rewritten to disk only now and then, so the
        snapshot never ages past ``response_snapshots.MAX_AGE``."""

        return cache_now() - render["saved_at"] >= SNAPSHOT_REWRITE_SECONDS

    def decorate_library_manga(item: dict, inputs: dict[str, Any]) -> dict:
        """Build the exact card counts without returning detail-only metadata."""

        item["author_entities"] = inputs["authors"]
        enriched = inputs["metadata"]
        metadata_data = attach_series_artwork(item, enriched)
        item["publication_signals"] = inputs["publication_signals"]
        item["_unit_context"] = {
            "preferred": settings.preferred_unit,
            "indexer_volumes": inputs["indexer_volumes"],
            "unobtainable_volumes": inputs["unobtainable_volumes"],
            "pending_volumes": inputs.get("pending_volumes", set()),
        }
        chapter_index = build_chapter_index(
            item,
            metadata_data,
            inputs["releases"],
            inputs["overrides"],
            chapter_map=inputs["chapter_map"],
        )
        item.pop("_unit_context", None)
        decorated = decorate_series_summary(
            item,
            metadata_data,
            chapter_index,
            missing_index_volumes=inputs.get("missing_index_volumes"),
        )
        _tell_both_counts(decorated, item, metadata_data, chapter_index)
        effective_unit = chapter_index.get("series_unit")
        decorated["effective_series_unit"] = (
            effective_unit
            if effective_unit in {"chapters", "volumes"}
            else "volumes"
            if chapter_index.get("unit") == "volume"
            else "chapters"
        )
        if metadata_data is not None:
            decorated["metadata"] = {
                key: metadata_data[key]
                for key in library_metadata_fields
                if key in metadata_data
            }
        return decorated

    def render_library_payload() -> bytes:
        with database.read_snapshot():
            unindexed = index_findings(database)
            unindexed_volumes = {
                mid: [
                    str(number)
                    for finding in findings
                    if finding.get("code") == "missing_chapter_index"
                    for number in finding.get("book_numbers") or []
                ]
                for mid, findings in unindexed.items()
            }
            revisions = {
                manga_id: (
                    *revision,
                    str(settings.preferred_unit),
                    ",".join(unindexed_volumes.get(manga_id, [])),
                )
                for manga_id, revision in manga_revisions(database).items()
            }
            now = cache_now()
            changed = [
                manga_id
                for manga_id, revision in revisions.items()
                if manga_id not in library_cards
                or library_cards[manga_id]["revision"] != revision
                or library_cards[manga_id]["expires_at"] <= now
            ]
            # One batch of series at a time. A cold library used to decode
            # every chapter of every series before the first card was freed.
            for start in range(0, len(changed), 24):
                inputs = changed_inputs(database, changed[start : start + 24])
                for manga_id, entry in inputs.items():
                    entry["missing_index_volumes"] = unindexed_volumes.get(manga_id, [])
                    card = decorate_library_manga(entry["manga"], entry)
                    library_cards[manga_id] = {
                        "revision": revisions[manga_id],
                        "expires_at": next_publication(entry["releases"], since=now),
                        "payload": fastjson.dumps(card),
                    }
                inputs.clear()
            for manga_id in library_cards.keys() - revisions.keys():
                del library_cards[manga_id]
            order = tuple(revisions)
            previous = library_render["payload"]
            if (
                not changed
                and previous is not None
                and library_render["order"] == order
            ):
                # The same cards in the same order: hand back the same bytes
                # object, so its ETag and gzip stay cached, and skip the
                # snapshot write unless the one on disk is getting old.
                if not snapshot_due(library_render):
                    return previous
                payload = previous
            else:
                # Cards are already encoded. Joining them is the response body;
                # the per-card bytes stay so the next revision can change one
                # series.
                payload = (
                    b"["
                    + b",".join(
                        library_cards[manga_id]["payload"] for manga_id in revisions
                    )
                    + b"]"
                )
            response_snapshots.save("library", {"payload": payload})
            library_render.update(order=order, payload=payload, saved_at=cache_now())
            return payload

    async def refresh_library_payload() -> bytes:
        async with library_cache_lock:
            revision = (
                *await run_revision(database.library_revision),
                str(settings.preferred_unit),
                cache_time_revision(),
            )
            if (
                library_cache["revision"] == revision
                and library_cache["payload"] is not None
            ):
                return library_cache["payload"]
            # Keep the previous complete snapshot published meanwhile. A cold
            # rebuild takes minutes on a large library, and ``cached=true``
            # readers would otherwise all queue behind it.
            payload = await run_api_blocking(render_library_payload)
            # Publish a complete snapshot even if the queue changed while it
            # was rendered. Keeping the starting revision guarantees that the
            # next request notices that race and schedules another refresh.
            library_cache["revision"] = revision
            if payload is not library_cache["payload"]:
                library_cache["payload"] = payload
                release_native_heap()
            return payload

    def schedule_library_refresh() -> None:
        current = library_cache.get("refresh_task")
        if current is not None and not current.done():
            return

        async def refresh() -> None:
            try:
                await refresh_library_payload()
            except Exception:  # noqa: BLE001 - the next request retries it
                logger.warning("Unable to refresh the Library response", exc_info=True)

        task = asyncio.create_task(refresh(), name="tankarr-library-cache-refresh")
        library_cache["refresh_task"] = task
        discovery_tasks.add(task)

        def completed(done: asyncio.Task[None]) -> None:
            discovery_tasks.discard(done)
            if library_cache.get("refresh_task") is done:
                library_cache["refresh_task"] = None

        task.add_done_callback(completed)

    async def cached_library_payload() -> bytes:
        revision = (
            *await run_revision(database.library_revision),
            str(settings.preferred_unit),
            cache_time_revision(),
        )
        cached_revision = library_cache.get("revision")
        cached_payload = library_cache.get("payload")
        if cached_revision == revision and cached_payload is not None:
            return cached_payload
        if cached_payload is not None and await run_revision(
            database.has_pending_download_jobs
        ):
            # Imports update both chapter and series timestamps. Serve the last
            # complete snapshot while exact counts are rebuilt off the event
            # loop only while a download queue is active; callers performing a
            # mutation can request ``fresh=true``.
            schedule_library_refresh()
            return cached_payload
        return await refresh_library_payload()

    series_cache: OrderedDict[tuple[str, bool], dict[str, Any]] = OrderedDict()
    series_cache_lock = asyncio.Lock()
    series_cache_limit = 32
    compact_chapter_fields = {
        "id",
        "manga_id",
        "volume",
        "chapter",
        "title",
        "language",
        "provider",
        "groups",
        "source_name",
        "publish_at",
        "source_url",
        "pages",
        "version",
        "monitored",
        "downloaded",
        "library_added_at",
        "library_added_estimated",
        "library_path",
        "queue_job_id",
        "queue_status",
        "blocked",
        "block_reason",
    }

    def compact_chapter_releases(chapter_index: dict[str, Any]) -> None:
        """Keep the series overview small; release search loads alternatives."""

        for slot in chapter_index.get("slots") or []:
            releases = slot.get("releases") or []
            slot["release_count"] = len(releases)
            slot["all_releases_blocked"] = bool(releases) and all(
                bool(release.get("blocked")) for release in releases
            )
            selected: list[dict[str, Any]] = []
            seen: set[str] = set()
            for release in [
                *releases[:1],
                *(item for item in releases[1:] if item.get("downloaded")),
            ]:
                release_id = str(release.get("id") or "")
                if not release_id or release_id in seen:
                    continue
                seen.add(release_id)
                selected.append(
                    {
                        field: release[field]
                        for field in compact_chapter_fields
                        if field in release
                    }
                )
            slot["releases"] = selected

    def render_series_payload(manga_id: str, compact: bool) -> bytes:
        with database.read_snapshot():
            return render_series_snapshot(manga_id, compact)

    def render_series_snapshot(manga_id: str, compact: bool) -> bytes:
        manga = database.get_manga(manga_id)
        manga["author_entities"] = database.list_manga_authors(manga_id)
        manga["chapters"] = database.list_chapters(
            manga_id, manga["preferred_language"]
        )
        blocked = database.blocked_releases(manga_id)
        quality = database.page_quality(manga_id)
        enriched = database.get_series_metadata(manga_id)
        links = ((enriched or {}).get("data") or {}).get("official_links")
        blocked = {
            **database.ranking_for(manga).refusals(
                manga["chapters"],
                official_hosts(links, language=manga["preferred_language"]),
            ),
            **blocked,
        }
        languages = {
            check["chapter_id"]: {
                key: check[key]
                for key in (
                    "expected",
                    "detected",
                    "confidence",
                    "verdict",
                    "source",
                    "sample_pages",
                    "pages_read",
                    "reason",
                    "checked_at",
                )
            }
            for check in database.language_checks(manga_id)
        }
        for chapter in manga["chapters"]:
            chapter["language_check"] = languages.get(str(chapter["id"]))
            block = blocked.get(str(chapter["id"]))
            chapter["blocked"] = block is not None
            chapter["block_reason"] = block["reason"] if block else None
            measured = quality.get(str(chapter["id"]))
            chapter["page_quality"] = (
                {
                    "verdict": measured["verdict"],
                    "reason": measured.get("reason") or "",
                    "whole_chapter": measured.get("whole_chapter") or "",
                }
                if measured
                else None
            )
        if enriched is not None:
            manga["metadata"] = enriched["data"]
            manga["metadata_last_enriched_at"] = enriched["last_enriched_at"]
            manga["metadata_last_synced_at"] = enriched["last_synced_at"]
            manga["metadata_last_error"] = enriched["last_error"]
            manga["metadata_source_status"] = enriched["source_status"]
        metadata_data = attach_series_artwork(manga, enriched)
        manga["volume_metadata"] = [
            attach_volume_artwork(manga_id, record)
            for record in database.list_volume_metadata(manga_id)
        ]
        overrides = database.list_volume_monitor_overrides(manga_id)
        manga["volume_monitor_overrides"] = overrides
        manga["chapter_index"] = build_chapter_index(
            manga,
            metadata_data,
            manga["chapters"],
            {entry["volume_key"]: entry["state"] for entry in overrides},
            chapter_map=database.chapter_map(manga_id),
        )
        manga["release_sources"] = database.list_release_sources(manga_id)
        manga["publication_signals"] = database.publication_signals(manga_id)
        manga["publication_pause"] = database.publication_pause(manga_id)
        manga["official_platforms"] = [
            platform
            for platform in official_platforms_for(
                manga,
                (enriched or {}).get("data") or {},
                installed_sources=installed_sources_cache["sources"],
                release_sources=manga["release_sources"],
            )
            if platform["free"]
        ]
        decorated = decorate_series_summary(
            manga,
            metadata_data,
            manga["chapter_index"],
            missing_index_volumes=missing_index_volumes(manga_id),
        )
        _tell_both_counts(decorated, manga, metadata_data, manga["chapter_index"])
        # The acquisition policy is global; the series page states it.
        decorated["complete_volumes_only"] = bool(settings.enforce_complete_volumes)
        if compact:
            # The chapter index already contains every logical slot and its
            # preferred release. Alternatives are fetched by the existing
            # chapter-search endpoint only when the operator asks for them.
            compact_chapter_releases(decorated["chapter_index"])
            decorated.pop("chapters", None)
        return fastjson.dumps(decorated)

    async def current_series_revision(manga_id: str) -> tuple[str, ...]:
        source_revision = repr(
            sorted(
                (
                    str(source.get("id") or source.get("pkg_name") or ""),
                    bool(source.get("obsolete")),
                )
                for source in installed_sources_cache["sources"]
            )
        )
        return (
            *await run_revision(database.manga_revision, manga_id),
            str(settings.preferred_unit),
            str(settings.enforce_complete_volumes),
            repr(database.source_ranking),
            source_revision,
            repr(await run_api_blocking(missing_index_volumes, manga_id)),
            cache_time_revision(),
        )

    def series_etag(revision: tuple[str, ...]) -> str:
        serialized = json.dumps(revision, separators=(",", ":")).encode("utf-8")
        return f'"series-{hashlib.sha256(serialized).hexdigest()[:24]}"'

    def operational_series_revision_change(
        previous: tuple[str, ...] | None, current: tuple[str, ...]
    ) -> bool:
        if previous is None or len(previous) != len(current):
            return False
        # Database.manga_revision fields 1, 7 and 9 represent chapter rows,
        # release blocks and active jobs. These change continuously while the
        # worker runs; metadata, mappings, source identities and settings do not.
        operational_fields = {1, 7, 9}
        return all(
            old == new
            for index, (old, new) in enumerate(zip(previous, current, strict=True))
            if index not in operational_fields
        )

    async def refresh_series_payload(
        manga_id: str, revision: tuple[str, ...], compact: bool
    ) -> tuple[bytes, tuple[str, ...]]:
        key = (manga_id, compact)
        payload = await run_api_blocking(render_series_payload, manga_id, compact)
        async with series_cache_lock:
            series_cache[key] = {
                "revision": revision,
                "payload": payload,
                "refresh_task": None,
                "refresh_revision": None,
            }
            series_cache.move_to_end(key)
            while len(series_cache) > series_cache_limit:
                series_cache.popitem(last=False)
        return payload, revision

    async def cached_series_payload(
        manga_id: str,
        revision: tuple[str, ...],
        compact: bool,
        *,
        fresh: bool,
    ) -> tuple[bytes, tuple[str, ...]]:
        key = (manga_id, compact)
        retry_after: asyncio.Task | None = None
        async with series_cache_lock:
            cached = series_cache.get(key)
            if (
                cached is not None
                and cached.get("payload") is not None
                and cached.get("revision") == revision
            ):
                series_cache.move_to_end(key)
                return cached["payload"], revision

            task = cached.get("refresh_task") if cached is not None else None
            task_revision = (
                cached.get("refresh_revision") if cached is not None else None
            )
            if task is not None and not task.done() and task_revision != revision:
                retry_after = task
            elif task is None or task.done():
                task = asyncio.create_task(
                    refresh_series_payload(manga_id, revision, compact),
                    name=f"tankarr-series-cache-{manga_id}",
                )
                discovery_tasks.add(task)
                task.add_done_callback(discovery_tasks.discard)
                if cached is None:
                    cached = {"revision": None, "payload": None}
                    series_cache[key] = cached
                cached["refresh_task"] = task
                cached["refresh_revision"] = revision

            if (
                not fresh
                and cached is not None
                and cached.get("payload") is not None
                and operational_series_revision_change(cached.get("revision"), revision)
            ):
                series_cache.move_to_end(key)
                return cached["payload"], cached["revision"]

        if retry_after is not None:
            try:
                await asyncio.shield(retry_after)
            except Exception:  # noqa: BLE001 - retry the caller's newer revision
                pass
            return await cached_series_payload(manga_id, revision, compact, fresh=fresh)
        assert task is not None
        return await asyncio.shield(task)

    wanted_chapter_fields = (
        "id",
        "volume",
        "chapter",
        "title",
        "provider",
        "source_name",
        "publish_at",
        "queue_status",
        "blocked",
        "block_reason",
        "slot_key",
        "recovery",
    )
    saved_wanted = response_snapshots.load("wanted")
    try:
        saved_wanted_revision = tuple(
            str(value) for value in json.loads(saved_wanted["revision"])
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        saved_wanted_revision = ()
    wanted_cache: dict[str, Any] = {
        "revision": None,
        "persisted_revision": saved_wanted_revision,
        "payload": saved_wanted.get("payload"),
        "compact_payload": saved_wanted.get("compact_payload"),
        "refresh_task": None,
        "startup_ready": False,
        "startup_snapshot": False,
    }
    wanted_cache_lock = asyncio.Lock()
    # The last compact body render_wanted_payloads built and when it was last
    # written to the response snapshot.
    wanted_render: dict[str, Any] = {"payload": None, "saved_at": 0.0}

    def compact_wanted_chapter(chapter: dict[str, Any]) -> dict[str, Any]:
        compact = {
            key: chapter.get(key) for key in wanted_chapter_fields if key in chapter
        }
        recovery = compact.get("recovery")
        # A slot nobody has searched yet carries the same boilerplate verdict
        # as every other one; the page says as much when the key is absent.
        # For a freshly added library it was half of the Wanted payload.
        if (
            isinstance(recovery, dict)
            and recovery.get("verdict") == "unsearched"
            and not recovery.get("channels")
        ):
            del compact["recovery"]
        return compact

    def render_wanted_payloads(revision: tuple[str, ...]) -> bytes:
        """The compact Wanted payload, the one the page reads.

        The complete payload (every alternative release of every slot) used
        to be rendered and persisted alongside it on every refresh although
        only API clients ask for it: five times the bytes, and past 64 MB the
        snapshot that paints Wanted after a restart was silently dropped. It
        is now rendered on the first request that wants it.
        """

        records = service.list_wanted()
        compact_records = [
            {
                **{key: value for key, value in entry.items() if key != "chapters"},
                "chapters": [
                    compact_wanted_chapter(chapter) for chapter in entry["chapters"]
                ],
            }
            for entry in records
        ]
        compact_payload = fastjson.dumps(compact_records)
        previous = wanted_render["payload"]
        if previous is not None and previous == compact_payload:
            # Nothing changed since the last render: hand back the same bytes
            # object, so its ETag and gzip stay cached, and skip the snapshot
            # write unless the one on disk is getting old.
            compact_payload = previous
            if not snapshot_due(wanted_render):
                return compact_payload
        response_snapshots.save(
            "wanted",
            {
                "compact_payload": compact_payload,
                "revision": json.dumps(revision, separators=(",", ":")).encode("utf-8"),
            },
        )
        wanted_render.update(payload=compact_payload, saved_at=cache_now())
        return compact_payload

    async def current_wanted_revision() -> tuple[str, ...]:
        return (
            *await run_revision(database.wanted_revision),
            str(settings.preferred_unit),
            repr(database.source_ranking),
            repr(sorted(database.deprioritised_sources)),
            cache_time_revision(),
        )

    async def refresh_wanted_payloads() -> None:
        async with wanted_cache_lock:
            revision = await current_wanted_revision()
            persisted_revision = wanted_cache.get("persisted_revision") or ()
            if wanted_cache["compact_payload"] is not None and persisted_revision:
                # A provider refresh rewrites timestamps even when its releases
                # did not change, so the raw table clocks almost never survive a
                # process restart. The snapshot is already tied to this database
                # inode, library scope and a bounded age. Adopt it for first paint
                # and reconcile it in the background on the first HTTP read.
                wanted_cache["revision"] = None
                wanted_cache["persisted_revision"] = ()
                wanted_cache["startup_ready"] = True
                wanted_cache["startup_snapshot"] = True
                return
            if (
                wanted_cache["revision"] == revision
                and wanted_cache["compact_payload"] is not None
            ):
                wanted_cache["startup_ready"] = True
                wanted_cache["startup_snapshot"] = False
                return
            compact_payload = await run_api_blocking(render_wanted_payloads, revision)
            # The starting revision deliberately stays attached to this
            # complete snapshot. A concurrent import then schedules one more
            # refresh instead of discarding useful work.
            wanted_cache["revision"] = revision
            wanted_cache["payload"] = None
            wanted_cache["compact_payload"] = compact_payload
            wanted_cache["startup_ready"] = True
            wanted_cache["startup_snapshot"] = False

    def schedule_wanted_refresh() -> asyncio.Task[None]:
        current = wanted_cache.get("refresh_task")
        if current is not None and not current.done():
            return current

        async def refresh() -> None:
            try:
                await refresh_wanted_payloads()
            except Exception:  # noqa: BLE001 - the next request retries it
                logger.warning("Unable to refresh the Wanted response", exc_info=True)

        task = asyncio.create_task(refresh(), name="tankarr-wanted-cache-refresh")
        wanted_cache["refresh_task"] = task
        discovery_tasks.add(task)

        def completed(done: asyncio.Task[None]) -> None:
            discovery_tasks.discard(done)
            if wanted_cache.get("refresh_task") is done:
                wanted_cache["refresh_task"] = None

        task.add_done_callback(completed)
        return task

    async def full_wanted_payload() -> bytes:
        """The complete payload of the revision the compact one is at."""

        async with wanted_cache_lock:
            payload = wanted_cache.get("payload")
            if payload is None:
                payload = await run_api_blocking(
                    lambda: fastjson.dumps(service.list_wanted())
                )
                wanted_cache["payload"] = payload
            return payload

    async def cached_wanted_payload(*, compact: bool, fresh: bool) -> bytes:
        compact_payload = await cached_compact_wanted_payload(fresh=fresh)
        if compact:
            return compact_payload
        return await full_wanted_payload()

    async def cached_compact_wanted_payload(*, fresh: bool) -> bytes:
        payload_key = "compact_payload"
        cached_payload = wanted_cache.get(payload_key)
        if cached_payload is not None and wanted_cache.get("startup_snapshot"):
            # First paint uses the saved snapshot. An explicit fresh request
            # joins the reconciliation below, so it cannot report a stale
            # empty Wanted list as the current state after a restart.
            schedule_wanted_refresh()
            if not fresh:
                return cached_payload
        if fresh:
            # A paint-first request may already have started a refresh for an
            # older revision. Wait until the cache reaches the revision seen
            # by this caller instead of merely waiting for that older task.
            for _attempt in range(3):
                requested_revision = await current_wanted_revision()
                if (
                    wanted_cache.get("revision") == requested_revision
                    and wanted_cache.get(payload_key) is not None
                ):
                    return wanted_cache[payload_key]
                await asyncio.shield(schedule_wanted_refresh())
            await refresh_wanted_payloads()
            return wanted_cache[payload_key]
        if cached_payload is not None and await run_revision(
            database.has_pending_download_jobs
        ):
            # Under sustained imports the revision necessarily changes every
            # few seconds. Paint first; the frontend's fresh request waits for
            # this coalesced rebuild without delaying the initial page.
            schedule_wanted_refresh()
            return cached_payload
        revision = await current_wanted_revision()
        if wanted_cache.get("revision") == revision and cached_payload is not None:
            return cached_payload
        if cached_payload is None:
            await refresh_wanted_payloads()
            return wanted_cache[payload_key]
        await refresh_wanted_payloads()
        return wanted_cache[payload_key]

    def enabled_search_language(raw: str | None) -> str:
        try:
            language = normalize_language_code(raw or settings.default_language)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if language not in settings.search_language_set:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Choose {language} under Settings > General > "
                    "Library languages before using it as a reading language."
                ),
            )
        return language

    # A full alignment lists every book the reader holds (nineteen pages of
    # 500 for this library) and walks every tracked row: 1 700 GraphQL calls
    # in three hours when it ran each minute, and the event-loop stalls that
    # made the health probe time out. Imports and deletions still reconcile
    # at once through the outbox; the periodic audit only has to catch drift.
    ALIGNMENT_INTERVAL_SECONDS = 1800.0

    library_moves = LibraryMoves(service)

    async def series_deletion_loop() -> None:
        while True:
            try:
                await service.process_series_deletions()
            except Exception:  # noqa: BLE001 - keep the durable worker alive
                logger.exception("Unable to process pending series cleanup")
            await asyncio.sleep(5)

    strip_store = StripScanStore(store_path(settings.data_dir))

    async def translation_strip_loop() -> None:
        """Read every library page once for leftover translation strips, gently."""

        await asyncio.sleep(900)  # let startup settle
        while True:
            try:
                folder_of = await asyncio.to_thread(service._series_folders)
                files = [
                    item
                    for item in await asyncio.to_thread(library_files, database)
                    if folder_of(item["manga_id"]) is not None
                ]
                release = next_unscanned(files, strip_store)
                if release is None:
                    await asyncio.sleep(3600)
                    continue
                root = folder_of(release["manga_id"])
                path = await asyncio.to_thread(
                    service._recorded_library_path, str(release["library_path"]), root
                )
                try:
                    pages = await asyncio.to_thread(scan_archive, path)
                except (OSError, ValueError, zipfile.BadZipFile):
                    pages = []
                await asyncio.to_thread(
                    strip_store.put, release["library_sha256"], pages
                )
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - retry later; the library may be offline
                logger.warning("Translation strip scan paused", exc_info=True)
                await asyncio.sleep(600)

    async def library_maintenance_loop() -> None:
        alignment_failures = 0
        next_alignment_at = 0.0
        while True:
            await asyncio.sleep(60)
            try:
                await service.recover_returned_folders()
            except Exception:  # noqa: BLE001 - its series stay closed until then
                logger.exception("Unable to check a library folder that is back")
            try:
                await service.retry_pending_komga_reconciliation()
            except Exception:  # noqa: BLE001 - the durable outbox remains retryable
                pass
            if service.komga_periodic_refresh_due():
                await service.refresh_komga_library(reason="periodic")
            elif monotonic() >= next_alignment_at:
                alignment = await service.reconcile_komga_library()
                if alignment.get("ready") or not alignment.get("configured", True):
                    alignment_failures = 0
                    next_alignment_at = monotonic() + ALIGNMENT_INTERVAL_SECONDS
                else:
                    # A failed alignment means Komga is still analyzing or
                    # unreachable. Retrying every minute only re-queues its
                    # work; back off exponentially (2 min → 30 min).
                    alignment_failures += 1
                    next_alignment_at = monotonic() + min(
                        60.0 * 2**alignment_failures, 1800.0
                    )
                if (
                    alignment.get("ready")
                    and metadata.komga is not None
                    and metadata.komga_sync_pending()
                ):
                    try:
                        alignment["metadata_sync"] = await metadata.sync_all_to_komga()
                    except Exception as exc:  # noqa: BLE001 - retry next run
                        alignment["metadata_sync_error"] = failure_text(exc)[:1000]
                    service.last_komga_library_alignment = alignment

    async def author_maintenance_loop() -> None:
        """Refresh one persisted MangaBaka staff page at a time."""

        next_credit_sync_at = 0.0
        await asyncio.sleep(10)
        while True:
            if monotonic() >= next_credit_sync_at:
                try:
                    await run_api_blocking(authors.sync_library)
                except Exception:  # noqa: BLE001 - retry without blocking the API
                    logger.warning(
                        "Unable to synchronize MangaBaka authors", exc_info=True
                    )
                next_credit_sync_at = monotonic() + 3600
            try:
                due = await run_api_blocking(
                    database.list_authors_due,
                    datetime.now(UTC).isoformat(),
                    limit=1,
                )
                if due and str(due[0]["id"]) not in author_refresh_pending:
                    await authors.refresh(str(due[0]["id"]))
            except Exception:  # noqa: BLE001 - per-author backoff is persisted
                logger.warning(
                    "Periodic MangaBaka author refresh failed", exc_info=True
                )
            await asyncio.sleep(120)

    def mutations_ready() -> bool:
        try:
            service.assert_mutations_allowed()
        except RecoveryBlocked:
            return False
        return True

    async def import_list_loop() -> None:
        """Sync the AniList import list every import_list_interval_hours."""

        next_run_at = 0.0
        await asyncio.sleep(60)  # let startup settle
        while True:
            if import_list.enabled and monotonic() >= next_run_at:
                try:
                    service.assert_mutations_allowed()
                except RecoveryBlocked:
                    await asyncio.sleep(60)  # adds wait until recovery is done
                    continue
                next_run_at = monotonic() + settings.import_list_interval_hours * 3600
                try:
                    await import_list.sync()
                except ImportListBusy:
                    pass  # a sync started by hand is running this pass
                except Exception:  # noqa: BLE001 - the next interval retries
                    logger.warning("AniList import list sync failed", exc_info=True)
            await asyncio.sleep(60)

    async def initialization_loop() -> None:
        """Recover and organize in the background until mutation safety is proven.

        Every step is guarded: an unhandled error here used to kill the task
        silently, and with it the worker that starts at the end - the app
        stayed up, answered every request, and never downloaded anything,
        reporting only "worker has not completed safe startup".
        """

        while True:
            try:
                try:
                    recovery = await service.recover_file_quarantines()
                except Exception as exc:  # noqa: BLE001 - expose and retry startup state
                    recovery = {
                        "library_available": False,
                        "warnings": [
                            f"Startup deletion recovery failed: {failure_text(exc)}"
                        ],
                        "recovery_blocked": True,
                        "initializing": True,
                    }
                    service.last_deletion_recovery = recovery
                if not recovery["recovery_blocked"]:
                    # Repair release units before deriving destinations.  A
                    # historical chapter classified as a book can otherwise
                    # collide with another source at startup and prevent both
                    # the worker and imports from ever starting.
                    await service.reconcile_persisted_explicit_chapters()
                    reader_gates_startup = getattr(
                        service.komga, "gates_readiness", True
                    )
                    organization = await service.organize_library(
                        reconcile_reader=reader_gates_startup
                    )
                    if not organization["organization_blocked"]:
                        metadata.last_title_migration = (
                            await metadata.apply_cached_titles()
                        )
                        # The second pass exists to move files under titles
                        # the migration just changed. With nothing changed
                        # it only repeats a full library walk at startup.
                        if int(metadata.last_title_migration.get("updated") or 0):
                            organization = await service.organize_library(
                                reconcile_reader=reader_gates_startup
                            )
                    if not organization["organization_blocked"]:
                        alignment = service.last_komga_library_alignment
                        if reader_gates_startup:
                            alignment = await service.reconcile_komga_library()
                        if not reader_gates_startup or alignment["ready"]:
                            # Reader metadata is cache warming, not a mutation
                            # safety gate.  The maintenance loop owns that
                            # potentially long synchronization after startup;
                            # waiting here used to leave the API unhealthy and
                            # could overlap a second full sync after 60s.
                            service.last_komga_library_alignment = alignment
                            database.prune_duplicate_queued_jobs()
                            reranked = 0
                            for manga_id in database.list_queued_manga_ids():
                                reranked += await service.rerank_queued_jobs(manga_id)
                            if reranked:
                                logger.info(
                                    "Re-ranked %d queued downloads to current sources",
                                    reranked,
                                )
                            # Warm Wanted before readiness opens. Its cold build is
                            # CPU-bound and used to land on the first browser request,
                            # making an otherwise ready application appear frozen.
                            # The worker starts immediately afterwards, so acquisition
                            # still cannot race the snapshot being published here.
                            await refresh_wanted_payloads()
                            await worker.start()
                            await translations.start()
                            await monitor.start()
                            await feed_sync.start()
                            await failed_retry.start()
                            await pending_releases.start()
                            await metadata.start()
                            await torrents.start()
                            await importer.resume_pending()
                            adds.start()
                            try:
                                await run_api_blocking(authors.sync_library)
                            except Exception:  # noqa: BLE001 - maintenance retries it
                                logger.warning(
                                    "Unable to build the MangaBaka author index",
                                    exc_info=True,
                                )
                            try:
                                await cached_library_payload()
                            except Exception:  # noqa: BLE001 - first request can rebuild it
                                logger.warning(
                                    "Unable to prebuild the Library response",
                                    exc_info=True,
                                )
                            return
            except Exception:  # noqa: BLE001 - never let startup die in silence
                logger.exception("Startup initialization failed; retrying in 30s")
            await asyncio.sleep(30)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        asyncio.get_running_loop().set_default_executor(blocking_executor)
        # Make the API available immediately, but fail readiness and every file
        # mutation closed until crash recovery and filesystem organization have
        # completed. Reader applications remain outside this lifecycle.
        service.last_deletion_recovery = {
            "library_available": False,
            "warnings": ["Startup deletion recovery is in progress"],
            "recovery_blocked": True,
            "initializing": True,
        }
        service.last_library_organization = service._organization_report(
            warnings=["Startup library organization is in progress"],
            organization_blocked=True,
            deferred=True,
            initializing=True,
        )
        native_reader_ready = isinstance(library_reader, NativeReaderLibrary)
        service.last_komga_library_alignment = {
            "configured": library_reader.configured,
            "ready": native_reader_ready,
            "triggered": False,
            "initializing": not native_reader_ready,
            **({"reader_independent": True} if native_reader_ready else {}),
        }
        lifecycle_tasks: list[asyncio.Task] = []
        if settings.restored_safe_mode:
            service.last_deletion_recovery["warnings"] = [
                "Restored safe mode: no background automation is running. Verify storage and configuration before restarting with TANKARR_RESTORED_SAFE_MODE=false."
            ]
        else:
            initialization_task = asyncio.create_task(
                initialization_loop(), name="tankarr-initialization"
            )
            lifecycle_tasks.extend(
                [
                    initialization_task,
                    asyncio.create_task(
                        run_indexer(settings, database, initialization_task),
                        name="tankarr-chapter-index",
                    ),
                    asyncio.create_task(
                        reader_vision.run(initialization_task),
                        name="tankarr-vision-index",
                    ),
                    asyncio.create_task(
                        reader_text.run(initialization_task),
                        name="tankarr-text-index",
                    ),
                    asyncio.create_task(library_maintenance_loop()),
                    asyncio.create_task(
                        translation_strip_loop(), name="tankarr-translation-strips"
                    ),
                    asyncio.create_task(
                        series_deletion_loop(), name="tankarr-series-cleanup"
                    ),
                    asyncio.create_task(
                        library_moves.loop(), name="tankarr-library-moves"
                    ),
                    asyncio.create_task(
                        author_maintenance_loop(), name="tankarr-author-maintenance"
                    ),
                    asyncio.create_task(
                        import_list_loop(), name="tankarr-import-lists"
                    ),
                    asyncio.create_task(requests.run(), name="tankarr-title-requests"),
                    asyncio.create_task(outbox.run(), name="tankarr-notifications"),
                    asyncio.create_task(
                        reading_lists.run(mutations_ready), name="tankarr-reading-lists"
                    ),
                    asyncio.create_task(
                        anilist_progress.run(), name="tankarr-anilist-progress"
                    ),
                    asyncio.create_task(
                        suwayomi_maintenance_loop(), name="tankarr-suwayomi-maintenance"
                    ),
                    asyncio.create_task(updates.run(), name="tankarr-update-check"),
                    asyncio.create_task(
                        maintenance.run(), name="tankarr-nightly-maintenance"
                    ),
                ]
            )
            if (
                settings.suwayomi_managed
                and settings.suwayomi_idle_shutdown_minutes > 0
            ):
                # Stay down until a download, search, or monitor pass needs it.
                lifecycle_tasks.append(
                    asyncio.create_task(
                        suwayomi_runtime.idle_loop(), name="tankarr-suwayomi-idle"
                    )
                )
            elif settings.suwayomi_managed and suwayomi_runtime.installed():
                lifecycle_tasks.append(
                    asyncio.create_task(
                        start_managed_suwayomi(), name="tankarr-suwayomi-start"
                    )
                )
            # Small libraries retain their zero-race startup path.
            await asyncio.wait({initialization_task}, timeout=0.25)
        yield
        lifecycle_tasks.extend(discovery_tasks)
        for task in lifecycle_tasks:
            task.cancel()
        for outcome in await asyncio.gather(*lifecycle_tasks, return_exceptions=True):
            if isinstance(outcome, Exception):
                logger.error(
                    "A background task had already failed before shutdown",
                    exc_info=outcome,
                )

        async def finish(close: Callable[[], Awaitable[Any]]) -> None:
            """Run one shutdown step; its failure must not skip the next ones."""

            try:
                await close()
            except (Exception, asyncio.CancelledError):  # noqa: BLE001 - reported
                logger.exception("A shutdown step failed; continuing the cleanup")

        await finish(reader_vision.stop)
        await finish(monitor.stop)
        await finish(feed_sync.stop)
        await finish(failed_retry.stop)
        await finish(pending_releases.stop)
        await finish(translations.stop)
        await finish(torrents.stop)
        await finish(metadata.stop)
        await finish(importer.stop)
        await finish(readonly_libraries.stop)
        await finish(worker.stop)
        await finish(suwayomi_runtime.aclose)
        status_snapshot_stop.set()
        for thread in status_snapshot_threads:
            thread.join(timeout=1)
        closed: set[int] = set()
        for registered in [*providers.values(), *retired_providers]:
            if id(registered) in closed:
                continue
            closed.add(id(registered))
            await finish(registered.aclose)
        await finish(qbittorrent.aclose)
        await finish(sabnzbd.aclose)
        api_executor.shutdown(wait=True, cancel_futures=True)
        revision_executor.shutdown(wait=True, cancel_futures=True)
        blocking_executor.shutdown(wait=True, cancel_futures=True)
        database.close()

    app = FastAPI(
        title="Tankarr",
        version=__version__,
        description="Headless comics monitor, downloader, and library organizer",
        lifespan=lifespan,
        # An unknown path is a 404, not a redirect that a client would follow
        # with its key.
        redirect_slashes=False,
    )
    app.add_middleware(RestoreSafetyMiddleware, settings=settings)
    app.add_middleware(
        AccessMiddleware,
        policies=ROUTE_POLICIES,
        visible=partial(parameters_visible, database),
    )
    app.add_middleware(AuthenticationMiddleware, manager=authentication)
    app.add_middleware(CrossOriginProtectionMiddleware)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=4)
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(AdoptedFileProtected)
    async def adopted_file_protected(_request: Request, exc: AdoptedFileProtected):
        # A managed-file operation reached a book in a read-only library.
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(RecoveryBlocked)
    async def recovery_blocked(_request: Request, exc: RecoveryBlocked):
        # Start-up recovery still holds changes: say so, not a bare 500.
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(LibraryRootUnavailable)
    async def library_folder_away(request: Request, exc: LibraryRootUnavailable):
        user = scope_principal(request.scope)
        # The message names the folder.
        detail = (
            str(exc)
            if user is not None and user.is_admin
            else "A library folder is not available"
        )
        return JSONResponse(status_code=503, content={"detail": detail})

    if settings.url_base:
        # Outermost: every other middleware and route sees the base as the
        # ASGI root_path and keeps working with root-relative paths.
        app.add_middleware(UrlBaseMiddleware, url_base=settings.url_base)
    app.state.settings = settings
    app.state.database = database
    app.state.reader_vision = reader_vision
    app.state.provider = provider
    app.state.providers = providers
    app.state.service = service
    app.state.release_sources = release_sources
    app.state.worker = worker
    app.state.maintenance = maintenance
    app.state.monitor = monitor
    app.state.translations = translations
    app.state.importer = importer
    app.state.readonly_libraries = readonly_libraries
    app.state.metadata = metadata
    app.state.artwork_thumbnails = artwork_thumbnails
    app.state.prowlarr = prowlarr
    app.state.qbittorrent = qbittorrent
    app.state.suwayomi_runtime = suwayomi_runtime
    app.state.komga_links = komga_links
    app.state.torrents = torrents
    app.state.authentication = authentication
    app.state.users = users
    register_oidc_routes(app, settings, authentication, users)
    end_shared_keys(settings, api_keys)
    end_former_owners_keys(settings, api_keys)
    register_user_routes(app, settings, users, api_keys)
    anilist_progress = register_anilist_progress_routes(
        app, settings, database, users, metadata.sources
    )
    app.state.anilist_progress = anilist_progress
    register_api_key_routes(app, api_keys)
    app.state.api_executor = api_executor
    app.state.revision_executor = revision_executor

    @app.get("/api/auth/status")
    async def authentication_status(request: Request):
        status = authentication.status(request.scope)
        if settings.oidc_disable_local_login:
            status["local_login_enabled"] = False
        if settings.oidc_enabled:
            status["oidc_login_url"] = f"{settings.url_base}/api/auth/oidc/login"
        return status

    @app.post("/api/auth/login")
    async def login(request: Request, credentials: LoginRequest):
        if authentication.method != "forms":
            raise HTTPException(
                status_code=409,
                detail="Forms authentication is not enabled",
            )
        client = client_address(request.scope)
        if settings.oidc_disable_local_login:
            # Hiding the form is not the control: this endpoint must refuse too.
            logger.warning(
                "Local sign-in rejected for account %s from %s; local login is disabled",
                authentication.loggable_name(credentials.username),
                client,
            )
            raise HTTPException(status_code=403, detail="Local login is disabled")
        try:
            user = await authentication.check_login(
                request.scope, credentials.username, credentials.password
            )
        except TooManyAttempts as exc:
            return too_many_attempts(exc.retry_after)
        except PermissionError:
            logger.warning(
                "Sign-in failed for account %s from %s",
                authentication.loggable_name(credentials.username),
                client,
            )
            raise HTTPException(
                status_code=401, detail="Invalid username or password"
            ) from None
        principal = authentication.principal(user)
        logger.info("User %r signed in from %s", credentials.username[:64], client)
        response = JSONResponse(
            {
                "configured": authentication.configured,
                "authenticated": True,
                "method": authentication.method,
                "username": principal.username,
                "role": principal.role,
            },
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(users.signed_in, user.id),
        )
        forwarded_scheme = request.headers.get("x-forwarded-proto", "").split(",")[0]
        cookie_options: dict[str, object] = {
            "key": SESSION_COOKIE,
            "value": authentication.create_session(
                remember=credentials.remember_me, user=user
            ),
            "httponly": True,
            "secure": (
                request.url.scheme == "https"
                or forwarded_scheme.strip().casefold() == "https"
            ),
            "samesite": "lax",
            "path": settings.url_base or "/",
        }
        if credentials.remember_me:
            cookie_options["max_age"] = 30 * 24 * 60 * 60
        response.set_cookie(**cookie_options)
        return response

    @app.post("/api/auth/logout")
    async def logout(request: Request):
        await run_api_blocking(
            authentication.revoke_session, request.cookies.get(SESSION_COOKIE)
        )
        response = JSONResponse(
            {"authenticated": False}, headers={"Cache-Control": "no-store"}
        )
        response.delete_cookie(
            SESSION_COOKIE, path=settings.url_base or "/", samesite="lax"
        )
        return response

    @app.get("/api/auth/api-key")
    async def read_api_key():
        key = await run_api_blocking(authentication.api_key)
        return JSONResponse({"api_key": key}, headers={"Cache-Control": "no-store"})

    @app.post("/api/auth/api-key/regenerate")
    async def regenerate_api_key(request: Request):
        key = await run_api_blocking(authentication.regenerate_api_key)
        logger.info("API key regenerated from %s", client_address(request.scope))
        return JSONResponse({"api_key": key}, headers={"Cache-Control": "no-store"})

    @app.get("/api/auth/release-push-key")
    async def read_release_push_key():
        key = await run_api_blocking(authentication.release_push_key.read)
        return JSONResponse({"api_key": key}, headers={"Cache-Control": "no-store"})

    @app.post("/api/auth/release-push-key")
    async def create_release_push_key(request: Request):
        key = await run_api_blocking(authentication.release_push_key.renew)
        logger.info("Release push key created from %s", client_address(request.scope))
        return JSONResponse({"api_key": key}, headers={"Cache-Control": "no-store"})

    @app.delete("/api/auth/release-push-key", status_code=204)
    async def delete_release_push_key(request: Request):
        await run_api_blocking(authentication.release_push_key.delete)
        logger.info("Release push key deleted from %s", client_address(request.scope))

    @app.post(RELEASE_PUSH_PATH)
    async def push_release(release: PushedRelease):
        """Judge a release that another tool announces, and take it if wanted."""

        try:
            return await release_push.push(release)
        except (ReleasePushBusy, RecoveryBlocked) as exc:
            raise HTTPException(503, str(exc), headers={"Retry-After": "60"}) from exc

    def reader_alignment_status() -> dict[str, Any]:
        kind = effective_reader_kind(settings)
        return {
            **(service.last_komga_library_alignment or {}),
            "reader": kind,
            "reader_label": READER_LABELS.get(kind, "Reader"),
        }

    def render_health() -> dict[str, Any]:
        return {
            "status": "ok",
            "restored_safe_mode": settings.restored_safe_mode,
            "version": __version__,
            "provider": provider.name,
            "providers": [
                {
                    "name": item.name,
                    "label": item.label,
                    "search_mode": item.search_mode,
                }
                for item in providers.values()
            ],
            "default_language": settings.default_language,
            "search_languages": list(settings.search_language_codes),
            "discovery_enabled": settings.discovery_enabled,
            "library_dir": str(settings.library_dir),
            "auth_configured": settings.auth_configured,
            "auth_method": settings.auth_method,
            "library_alignment": reader_alignment_status(),
            "komga_refresh": service.komga_refresh_status(),
            "ntfy_configured": service.notifier.configured,
            "notifications": service.notifier.configured_channels(),
            "library": service.library_status(),
            "deletion_recovery": service.last_deletion_recovery,
            "library_organization": service.last_library_organization,
            "download_worker": worker.status(),
            "download_tuning": (
                provider.page_concurrency.status()
                if hasattr(provider, "page_concurrency")
                else None
            ),
            "monitor": monitor.status(),
            "metadata": cached_metadata_status(),
            "torrents": torrents.status(),
            "requests": requests.status(),
        }

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "auth_configured": settings.auth_configured}

    @app.get("/api/system/health")
    async def system_health():
        return await run_api_blocking(render_health)

    @app.get("/api/ready")
    async def ready():
        try:
            await system_ready()
        except HTTPException:
            return JSONResponse({"status": "not_ready"}, status_code=503)
        return {"status": "ready"}

    @app.get("/api/system/ready")
    async def system_ready():
        library = await run_api_blocking(service.library_status)
        if not library["available"]:
            raise HTTPException(status_code=503, detail=library["reason"])
        if settings.restored_safe_mode:
            # Nothing else starts until safe mode is left, so there is nothing
            # to wait for: the installation can be opened and checked.
            return {"status": "ready", "library": library, "restored_safe_mode": True}
        recovery = service.last_deletion_recovery
        if recovery is None:
            raise HTTPException(
                status_code=503, detail="Deletion recovery has not completed"
            )
        if recovery is not None and recovery.get("recovery_blocked"):
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "Deletion recovery is incomplete",
                    "warnings": recovery["warnings"],
                },
            )
        organization = service.last_library_organization
        if organization is None:
            raise HTTPException(
                status_code=503, detail="Library organization has not completed"
            )
        if organization.get("organization_blocked"):
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "Library organization is incomplete",
                    "warnings": organization["warnings"],
                },
            )
        alignment = service.last_komga_library_alignment
        if getattr(service.komga, "gates_readiness", True) and (
            alignment is None or not alignment.get("ready")
        ):
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "Library filesystem audit is incomplete",
                    "alignment": alignment,
                },
            )
        if worker.task is None or worker.task.done():
            raise HTTPException(
                status_code=503,
                detail="Download worker has not completed safe startup",
            )
        if not wanted_cache["startup_ready"]:
            raise HTTPException(
                status_code=503,
                detail="Wanted cache has not completed startup warming",
            )
        return {
            "status": "ready",
            "library": library,
            "recovery": recovery,
            "organization": organization,
            "library_alignment": alignment,
        }

    def catalogue_source():
        for source in metadata.sources:
            if getattr(source, "name", "") == CATALOGUE_SOURCE:
                return source
        raise HTTPException(
            status_code=503, detail="The MangaBaka catalogue is not available"
        )

    async def catalogue_record(identifier: str) -> dict[str, Any]:
        external_id = parse_catalogue_id(identifier)
        if external_id is None:
            raise HTTPException(status_code=404, detail="Unknown catalogue id")
        try:
            record = await catalogue_source().get_series(external_id)
        except Exception as exc:  # noqa: BLE001 - upstream failure is the answer
            if (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == 404
            ):
                raise HTTPException(
                    status_code=404, detail="Catalogue record not found"
                ) from exc
            raise HTTPException(
                status_code=502, detail=f"MangaBaka lookup failed: {exc}"
            ) from exc
        if not record.get("external_id"):
            raise HTTPException(status_code=404, detail="Catalogue record not found")
        return record

    async def set_up_series(row: dict[str, Any]) -> None:
        await discover_new_series(
            row["manga_id"],
            monitor_new=bool(row["monitor_new"]),
            queue_backlog=bool(row["search"]),
            catalogue_id=row["catalogue_id"],
        )

    outbox = NotificationOutbox(settings, database, service.notifier)
    app.state.notification_outbox = outbox
    request_store = RequestStore(database)
    request_store.notices = RequestNotices(outbox)
    adds = CatalogueAdds(
        service,
        request_store,
        authors,
        refresh_authors=schedule_author_refresh,
        set_up=set_up_series,
        tasks=discovery_tasks,
    )
    requests = Requests(
        database,
        request_store,
        adds,
        catalogue_record=catalogue_record,
        library_payload=cached_library_payload,
    )
    app.state.requests = requests
    reading_lists = ReadingLists(settings, database, users, requests)
    app.state.reading_lists = reading_lists
    recommendations = Recommendations(database, requests, lambda: app.state.discovery)

    async def import_list_add_work(
        catalogue_id: str, language: str, monitor_mode: str
    ) -> str:
        """Add one import-list work; a lasting refusal becomes a skip."""

        try:
            record = await catalogue_record(catalogue_id)
        except HTTPException as exc:
            if exc.status_code == 404:
                raise ImportListSkip(str(exc.detail)) from exc
            raise RuntimeError(str(exc.detail)) from exc
        try:
            manga = await adds.add(record, language, monitor_mode)
        except FutureMonitoringUnavailable as exc:
            raise ImportListSkip(
                f"Not added: {exc}. Add it by hand with another monitor mode."
            ) from exc
        except ValueError as exc:  # already in the library
            raise ImportListSkip(str(exc)) from exc
        return str(manga["id"])

    import_list = AniListImportList(settings, database, add_work=import_list_add_work)
    app.state.import_list = import_list

    @app.get("/api/import-lists/anilist")
    async def anilist_import_list():
        return {
            **import_list.status(),
            "items": await run_api_blocking(import_list.items),
        }

    @app.post("/api/import-lists/anilist/sync")
    async def sync_anilist_import_list():
        if not import_list.enabled:
            raise HTTPException(
                status_code=409,
                detail="Save an AniList user name under Settings first",
            )
        try:
            service.assert_mutations_allowed()
            return await import_list.sync()
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ImportListBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ImportListError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/import-lists/anilist/preview")
    async def preview_anilist_import_list():
        """A dry run: what a sync would add now, with nothing written."""

        if not import_list.enabled:
            raise HTTPException(
                status_code=409,
                detail="Save an AniList user name under Settings first",
            )
        try:
            return await import_list.preview()
        except ImportListBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ImportListError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/import-lists/anilist/retry")
    async def retry_anilist_import_list(request: ImportListRetryRequest | None = None):
        """Queue skipped entries for the next sync (after a catalogue fix)."""

        if not import_list.enabled:
            raise HTTPException(
                status_code=409,
                detail="Save an AniList user name under Settings first",
            )
        external_ids = request.external_ids if request is not None else None
        queued = await run_api_blocking(import_list.retry_skipped, external_ids)
        return {"queued": queued}

    @app.get("/api/search")
    async def search(user: CurrentUser, q: str = Query(min_length=2, max_length=2_000)):
        parsed_query = urlsplit(q.strip())
        query_mode = (
            "url"
            if parsed_query.scheme.casefold() in {"http", "https"}
            and bool(parsed_query.hostname)
            else "title"
        )
        pasted_catalogue_id = parse_catalogue_id(q) if query_mode == "url" else None
        if query_mode == "url" and not pasted_catalogue_id:
            raise HTTPException(
                status_code=400,
                detail="Paste a MangaBaka series URL, or search by title",
            )
        # Identity-first: Add New searches the catalogue, never a download
        # site. Sources are mapped after the work is added.
        try:
            if pasted_catalogue_id:
                records = [await catalogue_source().get_series(pasted_catalogue_id)]
            else:
                records = await catalogue_source().search_series(q.strip(), limit=25)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - surface upstream state
            raise HTTPException(
                status_code=502,
                detail=f"MangaBaka search failed: {exc}"
                if user.is_admin
                else "The catalogue search failed",
            ) from exc
        # A work already in the library must not be offered again: Add would
        # either duplicate it or fail on the identity conflict.
        cards = mark_title_state(
            [
                {
                    **catalogue_card(record),
                    "content_rating": record.get("content_rating"),
                }
                for record in records
                if record.get("external_id")
            ],
            database.catalogue_identity_owners(),
        )
        cards = await requests.mark(user, visible_titles(database, user, cards))
        return {
            "results": cards,
            "works": cards,
            "errors": [],
            "releases": [],
            "release_matches": {},
        }

    def comic_runs_in_library() -> dict[str, str]:
        """Comic Vine id (or the series id itself) to library series."""

        owned: dict[str, str] = {}
        for item in database.list_manga():
            manga_id = str(item["id"])
            owned[manga_id] = manga_id
            for pin in database.list_manual_metadata_correlations(manga_id):
                if pin.get("source") == "comicvine" and pin.get("external_id"):
                    owned[str(pin["external_id"])] = manga_id
        return owned

    @app.get("/api/search/comics")
    async def search_comics(q: str = Query(min_length=2, max_length=200)):
        # Comic runs MangaBaka does not carry. A chosen run is added as a
        # manual work and then pinned to its Comic Vine identity.
        source = next(
            (item for item in metadata.sources if item.name == "comicvine"), None
        )
        if source is None or not source.configured:
            return {"results": []}
        try:
            records = await source.find_runs(q)
        except Exception as exc:  # noqa: BLE001 - the address holds the API key
            raise HTTPException(
                status_code=502, detail="Comic Vine search failed"
            ) from exc
        owned = await run_api_blocking(comic_runs_in_library)
        asked_name, asked_year = name_and_year(" ".join(q.split()))

        def is_named(record: dict[str, Any]) -> bool:
            return (
                run_key(record) == name_key(asked_name)
                and record["publisher"] in ENGLISH_PUBLISHERS
            )

        dated_as_asked = any(
            record["year"] == asked_year and is_named(record) for record in records
        )

        def dated_beside(record: dict[str, Any]) -> bool:
            """The run that was asked for, under the year before or after."""

            return (
                asked_year is not None
                and not dated_as_asked
                and record["year"] is not None
                and abs(record["year"] - asked_year) == 1
                and is_named(record)
            )

        pinned = {series for key, series in owned.items() if key != series}

        def place(record: dict[str, Any]) -> tuple[str, str | None]:
            """The title the run is added under, and its library series."""

            name = record["run_name"]
            count = record["chapter_count"]
            marks = [
                f"{count} issue" if count == 1 else f"{count} issues",
                f"Comic Vine {record['external_id']}",
            ]
            titles = [record["title"]] + [
                run_title(f"{name} ({mark})", record["year"], record["publisher"])
                for mark in marks
            ]
            if record["external_id"] in owned:
                return titles[0], owned[record["external_id"]]
            for title in titles:
                manga_id = f"local-{local_series_identity(title, [])[:32]}"
                if manga_id not in owned:
                    return title, None
                # Pinned to another run, it is a book of the same name and
                # year. Without a pin, the title is all there is to go by.
                if manga_id not in pinned:
                    return title, manga_id
            return titles[-1], manga_id

        # Translations of a work often say nothing where the original does.
        adult_names = {
            record["run_name"].casefold()
            for record in records
            if names_adult_content(
                record["run_name"], record["publisher"], record["description"]
            )
        }
        results = []
        for record in records:
            if not record["chapter_count"]:
                continue
            title, library_id = place(record)
            name = record["run_name"].casefold()
            results.append(
                {
                    "id": record["external_id"],
                    "title": title,
                    "year": record["year"],
                    "asked_year": asked_year if dated_beside(record) else None,
                    "publisher": record["publisher"],
                    "issue_count": record["chapter_count"],
                    "numbered_from_one": record["numbered_from_one"],
                    "collected": record["collected"],
                    "description": record["description"],
                    "cover_url": (record["cover"] or {}).get("url"),
                    "library_manga_id": library_id,
                    # The library has another run of this name and year.
                    "shares_title": library_id is None and title != record["title"],
                    "content_rating": "erotica" if name in adult_names else None,
                }
            )
        # The likeliest come first; nobody reads two hundred.
        return {"results": results[:MAX_COMIC_RUNS]}

    @app.get("/api/authors")
    async def list_authors():
        records = await run_api_blocking(database.list_author_identities)
        return {
            "authors": [
                {
                    "id": record["id"],
                    "name": record["display_name"],
                    "display_name_override": record["display_name_override"],
                    "aliases": [alias["name"] for alias in record["aliases"]],
                    "work_count": record["work_count"],
                    "library_manga_count": record["library_manga_count"],
                    "last_refreshed_at": record["last_refreshed_at"],
                    "last_refresh_error": record["last_refresh_error"],
                }
                for record in records
            ],
            "potential_duplicates": await run_api_blocking(authors.audit_duplicates),
        }

    @app.get("/api/authors/{author_id}")
    async def author_page(author_id: str):
        page = await run_api_blocking(authors.page, author_id)
        if page is None:
            raise HTTPException(status_code=404, detail="Author not found")
        # Works already in the library carry their library state (status,
        # counts, unit, language) so the author page answers "what do I
        # have of this author and is it complete" without opening each one.
        library_ids = {
            str(work.get("library_manga_id") or "")
            for work in page.get("works") or []
            if work.get("library_manga_id")
        }
        if library_ids:
            try:
                library_items = {
                    str(item["id"]): item
                    for item in json.loads(await cached_library_payload())
                }
            except Exception:  # noqa: BLE001 - the page stands without it
                library_items = {}
            for work in page.get("works") or []:
                item = library_items.get(str(work.get("library_manga_id") or ""))
                if not item:
                    continue
                work["library"] = {
                    key: item.get(key)
                    for key in (
                        "publication",
                        "library_count",
                        "library_status",
                        "library_status_override",
                        "status_override",
                        "preferred_language",
                        "monitor_mode",
                        "effective_series_unit",
                        "chapter_count",
                        "downloaded_count",
                        "category",
                    )
                }
                work["library"]["collected"] = bool(
                    (item.get("metadata") or {}).get("collected")
                )
        next_refresh_at = str(page.get("next_refresh_at") or "")
        if page["last_refreshed_at"] is None and (
            not next_refresh_at or next_refresh_at <= datetime.now(UTC).isoformat()
        ):
            schedule_author_refresh([str(page["id"])])
        return page

    @app.put("/api/authors/{author_id}/display-name")
    async def set_author_display_name(
        author_id: str, request: AuthorDisplayNameRequest
    ):
        try:
            page = await run_api_blocking(
                authors.set_display_name_override, author_id, request.display_name
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Author not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if request.display_name is None:
            # Restore the catalogue spelling now rather than at the next
            # daily pass.
            schedule_author_refresh([str(page["id"])])
        return page

    @app.post("/api/authors/{author_id}/refresh")
    async def refresh_author_page(author_id: str):
        try:
            return await authors.refresh(author_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Author not found") from exc
        except Exception as exc:  # noqa: BLE001 - surface the provider state
            raise HTTPException(
                status_code=502, detail=f"MangaBaka author refresh failed: {exc}"
            ) from exc

    requester_library = RequesterLibrary(database)

    @app.get("/api/manga")
    async def list_manga(
        request: Request,
        user: CurrentUser,
        fresh: bool = False,
        cached: bool = False,
    ):
        if cached and not fresh and library_cache["payload"] is not None:
            # The UI follows its initial paint with an exact freshness read.
            # Source refreshes invalidate counts even without active downloads.
            payload = library_cache["payload"]
            schedule_library_refresh()
        else:
            payload = (
                await refresh_library_payload()
                if fresh
                else await cached_library_payload()
            )
        if not user.is_admin:
            shown = await run_api_blocking(requester_library.render, payload, user)
            return await snapshot_response("library-requester", shown, request)
        return await snapshot_response("library", payload, request)

    async def reader_app_library(refresh: bool) -> bytes:
        if library_cache["payload"] is None:
            return await cached_library_payload()
        schedule_library_refresh()
        if refresh:
            # A cold rebuild can outlast the app's patience. The snapshot is
            # complete, and the next request gets the exact counts.
            await asyncio.wait(
                {library_cache["refresh_task"]}, timeout=READER_APP_REFRESH_SECONDS
            )
        return library_cache["payload"]

    @app.get("/api/manga/{manga_id}/preview")
    async def preview_manga(
        manga_id: str,
        language: str | None = Query(default=None, min_length=2, max_length=16),
        provider_name: str = Query(
            default="catalogue", alias="provider", max_length=32
        ),
    ):
        language = enabled_search_language(language)
        if provider_name == CATALOGUE_PROVIDER or manga_id.startswith("mb:"):
            record = await catalogue_record(manga_id)
            return service.preview_catalogue(record, language)
        try:
            return await service.preview_manga(
                manga_id,
                language,
                provider_name,
                metadata.preview_chapter_completeness,
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"Unknown provider: {provider_name}"
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Unable to preview manga: {exc}"
            ) from exc

    @app.post("/api/manga/manual", status_code=201)
    async def add_manual_manga(request: AddManualMangaRequest):
        language = enabled_search_language(request.language)
        try:
            manga = await service.add_manual_series(
                request.model_dump(exclude={"library_root"}),
                language,
                request.monitor_mode,
                library_root=request.library_root,
            )
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        result = decorate_manga(manga)
        result["queued"] = 0
        return result

    @app.post("/api/manga", status_code=201)
    async def add_manga(request: AddMangaRequest):
        language = enabled_search_language(request.language)
        if request.provider == CATALOGUE_PROVIDER or request.manga_id.startswith("mb:"):
            record = await catalogue_record(request.manga_id)
            try:
                manga = await adds.add(
                    record,
                    language,
                    request.monitor_mode,
                    series_unit=request.series_unit,
                    search_now=request.search_now,
                    library_root=request.library_root,
                )
            except FutureMonitoringUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except RecoveryBlocked as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            result = decorate_manga(database.get_manga(str(manga["id"])))
            result["queued"] = 0
            return result
        try:
            manga = await service.add_manga(
                request.manga_id,
                language,
                request.monitor_mode,
                request.provider,
                series_unit=request.series_unit,
                library_root=request.library_root,
            )
            queued = 0
            if request.monitor_mode in BACKLOG_MONITOR_MODES:
                queued = await monitor.queue_missing(request.manga_id)
            if str(manga.get("provider") or "") != "local":
                schedule_release_source_discovery(
                    request.manga_id,
                    monitor_new=request.monitor_mode in BACKLOG_MONITOR_MODES,
                    queue_backlog=request.monitor_mode in BACKLOG_MONITOR_MODES,
                )
            manga = decorate_manga(database.get_manga(request.manga_id))
            manga["queued"] = queued
            return manga
        except (FutureMonitoringUnavailable, LibraryRootError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Unable to add manga: {exc}"
            ) from exc

    # Upstream cover fetches pay a rate limiter and a TLS handshake; a small
    # in-memory LRU keeps the library grid's first paint fast.
    cover_cache: OrderedDict[tuple[str, str, str], tuple[bytes, str]] = OrderedDict()
    cover_cache_limit = 256

    async def _proxy_cover(provider_name: str, manga_id: str, filename: str):
        selected = providers.get(provider_name)
        if selected is None:
            raise HTTPException(status_code=404, detail="Unknown provider")
        key = (provider_name, manga_id, filename)
        cached = cover_cache.get(key)
        if cached is not None:
            cover_cache.move_to_end(key)
            content, media_type = cached
        else:
            try:
                content, media_type = await selected.get_cover(manga_id, filename)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(
                    status_code=502, detail="Unable to load cover"
                ) from exc
            cover_cache[key] = (content, media_type)
            if len(cover_cache) > cover_cache_limit:
                cover_cache.popitem(last=False)
        return Response(
            content=content,
            media_type=media_type,
            # Not public: a content limit may hide it from the next user.
            headers={"Cache-Control": "private, max-age=86400, immutable"},
        )

    @app.get(
        "/api/covers/{provider_name}/{manga_id}/{filename}", include_in_schema=False
    )
    async def manga_cover(provider_name: str, manga_id: str, filename: str):
        return await _proxy_cover(provider_name, manga_id, filename)

    @app.get("/api/manga/{manga_id}")
    async def get_manga(
        manga_id: str,
        request: Request,
        user: CurrentUser,
        compact: bool = Query(default=False),
        fresh: bool = Query(default=False),
    ):
        # A requester's page is a different document with its own validator.
        variant = f"compact={compact}" if user.is_admin else "requester"
        try:
            revision = await current_series_revision(manga_id)
            current_etag = series_etag((*revision, variant))
            requested_etag = request.headers.get("if-none-match")
            if requested_etag == current_etag:
                return Response(
                    status_code=304,
                    headers={
                        "ETag": current_etag,
                        "Cache-Control": "private, no-cache",
                    },
                )
            payload, payload_revision = await cached_series_payload(
                manga_id, revision, compact or not user.is_admin, fresh=fresh
            )
            etag = series_etag((*payload_revision, variant))
            if requested_etag == etag:
                return Response(
                    status_code=304,
                    headers={"ETag": etag, "Cache-Control": "private, no-cache"},
                )
            if not user.is_admin:
                payload = await run_api_blocking(requester_series_payload, payload)
            return Response(
                content=payload,
                media_type="application/json",
                headers={"ETag": etag, "Cache-Control": "private, no-cache"},
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc

    @app.get("/api/manga/{manga_id}/reader-link")
    async def manga_reader_link(manga_id: str, user: CurrentUser):
        if user.is_admin:
            return await get_manga_reader_link(manga_id, user_id=user.user_id)
        # Requesters read here; another reader server is the operator's.
        try:
            link = await run_api_blocking(
                native_reader_link, database, manga_id, user_id=user.user_id
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        owners = await run_api_blocking(database.catalogue_identity_owners)
        title_id = next(
            (
                catalogue_id(title)
                for title, owner in owners.items()
                if owner == manga_id
            ),
            None,
        )
        return requester_reader_link(link, title_id)

    async def get_manga_reader_link(manga_id: str, *, user_id: int = OWNER_ID):
        """Resolve the optional reader shortcut for one series."""

        try:
            return await resolve_reader_link(
                settings, database, komga_links, manga_id, user_id=user_id
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except Exception as exc:  # noqa: BLE001 - reader failures are not ours
            raise HTTPException(
                status_code=502, detail=f"Unable to resolve the reader series: {exc}"
            ) from exc

    @app.get("/api/metadata/status")
    async def metadata_status():
        return cached_metadata_status()

    @app.get("/api/metadata/audit")
    async def metadata_audit():
        """Series whose metadata a reader would notice is incomplete."""

        return await run_api_blocking(library_metadata_findings, database, strip_store)

    @app.get("/api/manga/{manga_id}/metadata")
    async def get_manga_metadata(manga_id: str):
        try:
            return metadata.metadata_for(manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc

    @app.post("/api/manga/{manga_id}/metadata/refresh")
    async def refresh_manga_metadata(manga_id: str):
        try:
            await service.refresh_metadata(manga_id)
            return await metadata.enrich_series(manga_id, force=True)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Metadata refresh failed: {exc}"
            ) from exc

    @app.get("/api/manga/{manga_id}/metadata/correlations")
    async def get_metadata_correlations(manga_id: str):
        try:
            return metadata.correlations_for(manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc

    @app.put("/api/manga/{manga_id}/metadata/correlations")
    async def update_metadata_correlations(
        manga_id: str, request: MetadataCorrelationsRequest
    ):
        try:
            return await metadata.update_manual_correlations(
                manga_id, request.correlations
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Metadata correlation update failed ({type(exc).__name__})",
            ) from exc

    @app.get("/api/manga/{manga_id}/artwork-candidates")
    async def get_artwork_candidates(manga_id: str):
        try:
            return metadata.artwork_candidates_for(manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc

    @app.put("/api/manga/{manga_id}/artwork-selection")
    async def update_artwork_selection(manga_id: str, request: ArtworkSelectionRequest):
        try:
            return await metadata.select_series_artwork(manga_id, request.candidate_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Manga or artwork candidate not found"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Artwork selection failed ({type(exc).__name__})",
            ) from exc

    @app.post("/api/manga/{manga_id}/artwork-upload")
    async def upload_artwork(manga_id: str, request: Request):
        content = await read_artwork_upload(request)
        try:
            return await metadata.upload_series_artwork(manga_id, content)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Artwork upload failed ({type(exc).__name__})",
            ) from exc

    @app.post("/api/manga/{manga_id}/volumes/{volume}/artwork-upload")
    async def upload_volume_artwork(manga_id: str, volume: str, request: Request):
        volume = require_volume_number(volume)
        content = await read_artwork_upload(request)
        try:
            return await metadata.upload_volume_artwork(manga_id, volume, content)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Volume not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Artwork upload failed ({type(exc).__name__})",
            ) from exc

    @app.delete("/api/manga/{manga_id}/volumes/{volume}/artwork-upload")
    async def delete_volume_artwork(manga_id: str, volume: str):
        volume = require_volume_number(volume)
        try:
            return await metadata.clear_volume_artwork(manga_id, volume)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Volume not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Artwork removal failed ({type(exc).__name__})",
            ) from exc

    @app.get(
        "/api/manga/{manga_id}/artwork-candidates/{candidate_id}",
        include_in_schema=False,
    )
    async def artwork_candidate(
        manga_id: str,
        candidate_id: str,
        v: str | None = Query(default=None, max_length=128),
    ):
        try:
            path, media_type, digest = metadata.artwork_candidate_response(
                manga_id, candidate_id
            )
            return FileResponse(
                path,
                media_type=media_type,
                headers=artwork_cache_headers(v, digest),
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="Artwork not found") from exc

    @app.post("/api/library/adopt-catalogue")
    async def adopt_catalogue():
        """Promote identified local-import series to catalogue works and map
        their download sources."""

        result = service.adopt_catalogue_identities()
        for manga_id in result["adopted"]:
            schedule_release_source_discovery(
                manga_id, monitor_new=False, queue_backlog=False
            )
        return {"adopted": len(result["adopted"]), "skipped": result["skipped"]}

    @app.post("/api/metadata/refresh", status_code=202)
    async def refresh_all_metadata(force: bool = Query(default=True)):
        return metadata.start_bulk_refresh(force=force)

    @app.get("/api/metadata/artwork/{manga_id}/series", include_in_schema=False)
    async def series_metadata_artwork(
        manga_id: str,
        request: Request,
        v: str | None = Query(default=None, max_length=128),
    ):
        try:
            path, media_type, digest = metadata.artwork_response(manga_id)
            headers = artwork_cache_headers(v, digest)
            if (
                headers.get("ETag")
                and request.headers.get("if-none-match") == headers["ETag"]
            ):
                return Response(status_code=304, headers=headers)
            return FileResponse(
                path,
                media_type=media_type,
                headers=headers,
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="Artwork not found") from exc

    async def metadata_artwork_thumbnail(
        manga_id: str,
        width: int,
        *,
        volume: str | None,
        requested_version: str | None,
        request: Request,
    ) -> Response:
        if width not in SUPPORTED_ARTWORK_THUMBNAIL_WIDTHS:
            raise HTTPException(status_code=404, detail="Thumbnail size not found")
        try:
            source, _media_type, digest = metadata.artwork_response(manga_id, volume)
            digest = normalized_artwork_sha256(digest)
            if digest:
                headers = artwork_cache_headers(requested_version, digest)
                headers["ETag"] = (
                    f'"sha256-{digest}-thumb-w{width}-v{ARTWORK_THUMBNAIL_VERSION}"'
                )
                if request.headers.get("if-none-match") == headers["ETag"]:
                    return Response(status_code=304, headers=headers)
            path, digest = await artwork_thumbnails.get(source, digest, width)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="Artwork not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        headers = artwork_cache_headers(requested_version, digest)
        headers["ETag"] = (
            f'"sha256-{digest}-thumb-w{width}-v{ARTWORK_THUMBNAIL_VERSION}"'
        )
        if request.headers.get("if-none-match") == headers["ETag"]:
            return Response(status_code=304, headers=headers)
        return FileResponse(path, media_type="image/webp", headers=headers)

    @app.get(
        "/api/metadata/artwork/{manga_id}/series/thumbnail/{width}",
        include_in_schema=False,
    )
    async def series_metadata_artwork_thumbnail(
        manga_id: str,
        width: int,
        request: Request,
        v: str | None = Query(default=None, max_length=128),
    ):
        return await metadata_artwork_thumbnail(
            manga_id, width, volume=None, requested_version=v, request=request
        )

    @app.get(
        "/api/metadata/artwork/{manga_id}/volumes/{volume}",
        include_in_schema=False,
    )
    async def volume_metadata_artwork(
        manga_id: str,
        volume: str,
        request: Request,
        v: str | None = Query(default=None, max_length=128),
    ):
        try:
            path, media_type, digest = metadata.artwork_response(manga_id, volume)
            headers = artwork_cache_headers(v, digest)
            if (
                headers.get("ETag")
                and request.headers.get("if-none-match") == headers["ETag"]
            ):
                return Response(status_code=304, headers=headers)
            return FileResponse(
                path,
                media_type=media_type,
                headers=headers,
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="Artwork not found") from exc

    @app.get(
        "/api/metadata/artwork/{manga_id}/volumes/{volume}/thumbnail/{width}",
        include_in_schema=False,
    )
    async def volume_metadata_artwork_thumbnail(
        manga_id: str,
        volume: str,
        width: int,
        request: Request,
        v: str | None = Query(default=None, max_length=128),
    ):
        return await metadata_artwork_thumbnail(
            manga_id, width, volume=volume, requested_version=v, request=request
        )

    @app.get(
        "/api/manga/{manga_id}/delete-preview",
        response_model=MangaDeletionPreview,
    )
    async def preview_manga_deletion(manga_id: str):
        try:
            return await service.preview_manga_deletion(manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (ActiveDownloadJobsError, UnsafeLibraryPath) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"Unable to preview manga deletion: {exc}"
            ) from exc

    @app.delete("/api/manga/{manga_id}")
    async def delete_manga(
        manga_id: str,
        delete_files: bool = Query(default=False),
        background: bool | None = Query(default=None),
        confirmation_snapshot: str | None = Query(
            default=None, min_length=64, max_length=64, pattern="^[0-9a-f]{64}$"
        ),
    ):
        try:
            if background is True or (
                background is None and confirmation_snapshot is None
            ):
                return await service.enqueue_manga_deletion(
                    manga_id, delete_files=delete_files
                )
            return await service.delete_manga(
                manga_id,
                delete_files=delete_files,
                confirmation_snapshot=confirmation_snapshot,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (
            ActiveDownloadJobsError,
            StaleMangaDeletionError,
            UnsafeLibraryPath,
        ) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"Unable to delete manga: {exc}"
            ) from exc

    @app.delete("/api/manga/{manga_id}/chapters/{chapter_id}/file")
    async def delete_chapter_file(manga_id: str, chapter_id: str):
        try:
            return await service.delete_chapter_file(manga_id, chapter_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Chapter not found") from exc
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (
            ActiveDownloadJobsError,
            AdoptedFileProtected,
            UnsafeLibraryPath,
        ) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"Unable to delete chapter file: {exc}"
            ) from exc

    @app.delete("/api/manga/{manga_id}/chapters/files")
    async def delete_chapter_files_bulk(
        manga_id: str, chapter_id: list[str] = Query(default=[])
    ):
        """Delete several chapter files of one series in one operation: one
        safety scan and one reader reconciliation instead of one per file."""

        if not chapter_id:
            raise HTTPException(status_code=422, detail="chapter_id is required")
        try:
            return await service.delete_chapter_files(manga_id, list(chapter_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Series not found") from exc
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (
            ActiveDownloadJobsError,
            AdoptedFileProtected,
            UnsafeLibraryPath,
        ) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.delete("/api/manga/{manga_id}/volumes/{volume}/files")
    async def delete_volume_files(
        manga_id: str,
        volume: str,
        language: str | None = Query(default=None, min_length=2, max_length=16),
        expected_downloaded_count: int | None = Query(default=None, ge=0),
        expected_chapter_id: list[str] | None = Query(default=None),
    ):
        try:
            return await service.delete_volume_files(
                manga_id,
                volume,
                language,
                expected_downloaded_count,
                expected_chapter_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Volume not found") from exc
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (
            ActiveDownloadJobsError,
            AdoptedFileProtected,
            StaleVolumeDeletionError,
            UnsafeLibraryPath,
        ) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"Unable to delete volume files: {exc}"
            ) from exc

    @app.get("/api/manga/{manga_id}/units")
    async def series_units(manga_id: str):
        try:
            return await run_api_blocking(
                load_series_units,
                database,
                manga_id,
                str(getattr(settings, "preferred_unit", "volumes") or "volumes"),
                sync=True,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Series not found") from exc

    @app.get("/api/manga/{manga_id}/comic-editions")
    async def comic_editions_preview(manga_id: str):
        from tankarr.comic_editions import build_comic_edition_map
        from tankarr.metadata.metron import metron_issues_to_edition_inputs

        def _load() -> dict[str, Any]:
            manga = database.get_manga(manga_id)
            records = database.list_metadata_source_records(manga_id)
            issue_records = [
                item["data"]
                for item in records
                if item.get("source") == "metron"
                and item.get("entity_type") in {"issue", "volume"}
                and isinstance(item.get("data"), dict)
            ]
            issue_refs, editions = metron_issues_to_edition_inputs(
                str(manga.get("title") or ""),
                issue_records,
                language=str(manga.get("preferred_language") or "en"),
            )
            return {
                "manga_id": manga_id,
                **build_comic_edition_map(
                    str(manga.get("title") or ""),
                    issue_refs,
                    editions,
                ),
            }

        try:
            return await run_api_blocking(_load)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Series not found") from exc

    @app.get("/api/manga/{manga_id}/duplicates")
    async def list_duplicate_files(
        manga_id: str, volume: str | None = Query(default=None, max_length=64)
    ):
        try:
            chapters = await run_api_blocking(service.duplicate_chapter_files, manga_id)
            if volume is not None:
                chapters = [
                    chapter
                    for chapter in chapters
                    if canonical_number(chapter["duplicate_of_volume"])
                    == canonical_number(volume)
                ]
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Series not found") from exc
        return {"manga_id": manga_id, "chapters": chapters, "count": len(chapters)}

    @app.delete("/api/manga/{manga_id}/duplicates/files")
    async def delete_duplicate_files(
        manga_id: str,
        expected_chapter_id: list[str] | None = Query(default=None),
        volume: str | None = Query(default=None, max_length=64),
        recycle: bool = False,
    ):
        try:
            if (volume is not None or recycle) and expected_chapter_id is None:
                raise StaleVolumeDeletionError(
                    "Preview the duplicate files and confirm their IDs before retirement."
                )
            return await service.delete_duplicate_chapter_files(
                manga_id, expected_chapter_id, volume=volume, recycle=recycle
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Series not found") from exc
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (
            ActiveDownloadJobsError,
            StaleVolumeDeletionError,
            UnsafeLibraryPath,
        ) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"Unable to delete duplicate files: {exc}"
            ) from exc

    @app.patch("/api/manga/{manga_id}")
    async def update_manga(manga_id: str, request: UpdateMangaRequest):
        updates = request.model_dump(exclude_none=True)
        if "assemble_books_automatically" in updates:
            raise HTTPException(
                422, "Automatic assembly is a global setting; use Settings"
            )
        try:
            service.assert_mutations_allowed()
            queued = 0
            direct_updates = {
                key: updates[key]
                for key in (
                    "preferred_language",
                    "status_override",
                    "library_status_override",
                    "verified_chapter_count",
                    "verified_chapter_source",
                    "expected_count_override",
                    "edition_book_count",
                    "reader_mode_override",
                    "reader_direction_override",
                )
                if key in updates
            }
            if "quality_profile_id" in request.model_fields_set:
                direct_updates["quality_profile_id"] = request.quality_profile_id
            if "category_override" in request.model_fields_set:
                chosen = request.category_override
                direct_updates["category_override"] = (
                    None if chosen in (None, "automatic") else chosen
                )
            if "authors_override" in updates:
                chosen = updates["authors_override"]
                database.set_manga_authors_override(
                    manga_id, None if chosen == "automatic" else list(chosen)
                )
            if "series_unit" in updates:
                chosen = updates["series_unit"]
                if chosen == "automatic":
                    direct_updates["series_unit_override"] = None
                    direct_updates["series_unit_strategy"] = None
                else:
                    direct_updates["series_unit_override"] = chosen
                    direct_updates["series_unit_strategy"] = {
                        "operator": True,
                        "unit": chosen,
                    }
            if "reader_mode" in updates:
                chosen = updates["reader_mode"]
                direct_updates["reader_mode_override"] = (
                    None if chosen == "automatic" else chosen
                )
            if "reader_direction" in updates:
                chosen = updates["reader_direction"]
                direct_updates["reader_direction_override"] = (
                    None if chosen == "automatic" else chosen
                )
            expected_override = direct_updates.get("expected_count_override")
            if expected_override is not None and expected_override != "automatic":
                # The count is in the unit the series has after this change.
                current = decorate_manga(
                    {
                        **database.get_manga(manga_id),
                        **{
                            key: direct_updates[key]
                            for key in (
                                "series_unit_override",
                                "series_unit_strategy",
                                "category_override",
                            )
                            if key in direct_updates
                        },
                    }
                )
                counts = current["library_count"]
                expected_count = int(expected_override)
                # Decimal extras and split files do not raise the minimum
                # number of main chapters in a manually corrected edition.
                minimum_count = (
                    current.get("logical_downloaded_count", counts["downloaded_count"])
                    if counts["unit"] == "chapter"
                    else counts["downloaded_count"]
                )
                if expected_count < int(minimum_count):
                    raise ValueError(
                        "Expected edition count cannot be lower than the number "
                        "of imported files"
                    )
                direct_updates["expected_count_unit_override"] = counts["unit"]
            elif expected_override is None and "series_unit" in updates:
                direct_updates.update(
                    _recounted_comic(
                        database.get_manga(manga_id),
                        updates["series_unit"],
                        direct_updates.get("category_override"),
                    )
                )
            if direct_updates:
                database.update_manga(manga_id, direct_updates)
            settle_books = (
                "series_unit" in updates and updates["series_unit"] == "volumes"
            )
            if "authors_override" in updates and settings.metadata_enabled:
                # Rebuild the canonical record now so the corrected credits
                # reach the series page and the reader's library at once.
                await metadata.enrich_series(manga_id, force=False)
            if "preferred_language" in updates:
                refresh_volume_releases(database, manga_id=manga_id)
                await monitor.refresh_one(manga_id)
            if "monitor_mode" in updates:
                configured = await monitor.configure_monitor_mode(
                    manga_id, updates["monitor_mode"]
                )
                queued += int(configured.pop("queued", 0))
            elif "preferred_language" in updates:
                manga = database.get_manga(manga_id)
                if manga["monitor_mode"] in BACKLOG_MONITOR_MODES:
                    queued += await monitor.queue_missing(manga_id)
            manga = database.get_manga(manga_id)
            manga["queued"] = queued
            if settle_books:
                try:
                    await service.retire_redundant_chapter_files(manga_id)
                except Exception as exc:  # noqa: BLE001 - the monitor pass retries
                    logger.info("Could not settle books of %s: %s", manga_id, exc)
            return decorate_manga(manga)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Unable to update manga: {exc}"
            ) from exc

    @app.post("/api/manga/{manga_id}/rename")
    async def rename_manga(manga_id: str, request: RenameMangaRequest):
        try:
            result = await service.rename_manga(manga_id, request.title)
            if result.get("updated") and metadata.komga is not None:
                result["komga"] = await metadata.sync_to_komga(manga_id, force=True)
            return result
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (
            FileExistsError,
            SeriesRenameError,
            UnsafeLibraryPath,
            ValueError,
        ) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Unable to rename manga: {failure_text(exc)}",
            ) from exc

    @app.post("/api/manga/{manga_id}/search")
    async def search_missing(manga_id: str):
        """Refresh and correlate direct sources, then queue verified releases."""

        # A person asked: the Wanted pass looks at this series again next time
        # instead of waiting out the back-off ladder, and the indexers are
        # asked again now rather than in seven days (their last "nothing" or
        # "needs review" was given under rules that may since have changed).
        try:
            database.reset_wanted_search_state(manga_id)
            database.forget_indexer_answers(manga_id)
        except Exception:  # noqa: BLE001 - cadence is an optimisation
            pass

        try:
            service.assert_mutations_allowed()
            manga = database.get_manga(manga_id)
            origin = await service.refresh_manga(manga_id, manga["preferred_language"])
            discovered = await release_sources.discover_and_refresh(
                manga_id,
                monitor_new=manga["monitor_mode"] in BACKLOG_MONITOR_MODES,
            )
            # The whole ladder, as on add and in the Wanted pass: sources,
            # then the indexers by chapter and by book, then the archives.
            searched = await monitor.search_wanted_series(manga_id, trigger="manual")
            queued = int(searched.get("queued") or 0)
            origin_adapter = providers.get(str(manga.get("provider") or ""))
            origin_status = {
                "provider": str(manga.get("provider") or "local"),
                "label": str(
                    manga.get("source_name")
                    or getattr(origin_adapter, "label", None)
                    or manga.get("provider")
                    or "Local"
                ),
                "state": "matched",
                "provider_manga_id": manga_id,
                "title": manga["title"],
                "releases": int(origin.get("seen") or 0),
                "new": len(origin.get("new_chapter_ids") or []),
                "confidence": 1.0,
                "reason": "Origin download source",
            }
            return {
                "manga_id": manga_id,
                "queued": queued,
                "searched": int(searched.get("searched") or 0),
                "seen": int(origin.get("seen") or 0) + int(discovered["seen"]),
                "new": len(origin.get("new_chapter_ids") or [])
                + int(discovered["new"]),
                "sources": [origin_status, *discovered["sources"]],
                "errors": discovered["errors"],
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Missing release search failed: {exc}"
            ) from exc

    @app.delete(
        "/api/manga/{manga_id}/release-sources/{provider}/{provider_manga_id:path}"
    )
    async def remove_release_source(
        manga_id: str, provider: str, provider_manga_id: str
    ):
        try:
            return await service.remove_release_source(
                manga_id, provider, provider_manga_id
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Release source not found"
            ) from exc

    @app.post("/api/manga/{manga_id}/release-sources", status_code=201)
    async def add_release_source(manga_id: str, request: AddReleaseSourceRequest):
        """Manually map one provider series as a verified release source.

        Automatic discovery refuses ambiguous candidates by design (equal-title
        editions on one source, for example). This is the operator's explicit,
        audited override for exactly that case.
        """

        try:
            service.assert_mutations_allowed()
            manga = database.get_manga(manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if request.provider in {"local", str(manga.get("provider") or "")}:
            raise HTTPException(
                status_code=409,
                detail="This provider already anchors the series",
            )
        adapter = providers.get(request.provider)
        if adapter is None:
            raise HTTPException(
                status_code=404,
                detail=f"Unknown or disabled provider: {request.provider}",
            )
        preferred = str(manga["preferred_language"])
        translation_on = bool(settings.translation_enabled)
        if not translation_on and not adapter.supports_language(preferred):
            raise HTTPException(409, "Source does not support the series language")
        try:
            detail = await adapter.get_manga(request.provider_manga_id)
            try:
                language = source_mapping_language(
                    preferred,
                    list(detail.get("available_languages") or []),
                    translation_enabled=translation_on,
                )
            except ValueError as exc:
                raise HTTPException(
                    409, "Source does not support the series language"
                ) from exc
            if not adapter.supports_language(language):
                raise HTTPException(409, "Source does not support the series language")
            chapters = await adapter.list_chapters(request.provider_manga_id, language)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced as one gateway error
            raise HTTPException(
                status_code=502,
                detail=redact_secrets(f"Unable to inspect the source series: {exc}"),
            ) from exc
        try:
            mapping = database.upsert_release_source(
                manga_id,
                provider=request.provider,
                provider_manga_id=str(request.provider_manga_id),
                title=str(detail.get("title") or request.provider_manga_id),
                source_url=str(detail.get("source_url") or "") or None,
                source_name=str(detail.get("source_name") or "") or None,
                language=language,
                match_confidence=1.0,
                match_reason="Manual operator mapping",
                verified_by="manual",
            )
        except ReleaseSourceOwned as exc:
            raise HTTPException(409, redact_secrets(str(exc))) from exc
        # Only a successfully verified manual mapping replaces a refusal.
        database.clear_release_source_rejection(
            manga_id, request.provider, request.provider_manga_id
        )
        monitor_new = manga["monitor_mode"] in BACKLOG_MONITOR_MODES
        inserted = database.upsert_chapters(manga_id, chapters, monitor_new=monitor_new)
        database.record_release_source_result(
            manga_id, request.provider, str(request.provider_manga_id)
        )
        if request.prefer:
            source_id = str(detail.get("source_id") or "")
            preferred_source = (
                f"{request.provider}:{source_id}" if source_id else request.provider
            )
            database.update_manga(manga_id, {"preferred_source_key": preferred_source})
            await service.rerank_queued_jobs(manga_id)
        queued = await monitor.queue_missing(manga_id) if monitor_new else 0
        # Preferred-language downloads are queued above. A source in another
        # language fills only the slots those downloads cannot.
        if translation_on and language != preferred.casefold():
            queued += await translations.queue_missing(manga_id)
        return {
            "mapping": mapping,
            "releases": int(inserted["seen"]),
            "new": len(inserted["new_chapter_ids"]),
            "queued": queued,
        }

    @app.get("/api/manga/{manga_id}/release-source-candidates")
    async def release_source_candidates(
        manga_id: str, q: str = Query(min_length=1, max_length=200)
    ):
        try:
            manga = database.get_manga(manga_id)
        except KeyError:
            raise HTTPException(404, "Manga not found") from None
        preferred = str(manga["preferred_language"]).casefold()
        translation_on = bool(settings.translation_enabled)
        candidates = []
        errors = []
        seen: set[tuple[str, str]] = set()

        async def search_languages(adapter) -> list[str]:
            languages = [preferred]
            catalog = getattr(adapter, "source_catalog", None)
            if not translation_on or catalog is None:
                return languages
            try:
                async with asyncio.timeout(15):
                    listed = await catalog(
                        tuple(settings.translation_discovery_language_codes)
                    )
            except Exception:  # noqa: BLE001 - the series language search still runs
                return languages
            for item in listed:
                if not item.get("enabled", True):
                    continue
                code = str(item.get("language") or "").strip().casefold()
                if code and code not in languages and adapter.supports_language(code):
                    languages.append(code)
            return languages

        for name, adapter in providers.items():
            if name in {
                "local",
                str(manga.get("provider") or ""),
            } or not adapter.supports_language(preferred):
                continue
            try:
                languages = await search_languages(adapter)
                async with asyncio.timeout(60):
                    found = []
                    for search_language in languages:
                        try:
                            batch, _ = await adapter.search_with_diagnostics(
                                q.strip(), search_language, limit=20
                            )
                        except Exception:  # noqa: BLE001 - one language must not hide the others
                            if search_language == preferred:
                                raise
                            continue
                        found.extend(batch)
                for item in found:
                    offered = [
                        str(code).strip().casefold()
                        for code in item.get("available_languages") or []
                        if str(code).strip()
                    ]
                    if offered and preferred not in offered:
                        if not translation_on:
                            continue
                        candidate_language = offered[0]
                    else:
                        candidate_language = preferred
                    identity = (name, str(item["id"]))
                    if identity in seen:
                        continue
                    seen.add(identity)
                    candidates.append(
                        {
                            "provider": name,
                            "id": str(item["id"]),
                            "title": str(item["title"]),
                            "source_name": item.get("source_name") or name,
                            "source_id": item.get("source_id"),
                            "language": candidate_language,
                        }
                    )
            except TimeoutError:
                errors.append(
                    {
                        "provider": name,
                        "error": "Source search timed out. Try again later.",
                    }
                )
            except Exception:  # noqa: BLE001 - partial results remain usable
                errors.append(
                    {
                        "provider": name,
                        "error": "Source search failed. Try again later.",
                    }
                )
        return {"candidates": candidates, "errors": errors}

    @app.delete("/api/manga/{manga_id}/release-source-preference")
    async def clear_release_source_preference(manga_id: str):
        service.assert_mutations_allowed()
        try:
            result = database.update_manga(manga_id, {"preferred_source_key": None})
        except KeyError:
            raise HTTPException(404, "Manga not found") from None
        await service.rerank_queued_jobs(manga_id)
        return result

    async def explain_search(
        manga_id: str, results: list[dict], *, series: Any = None, **slot
    ) -> Any:
        """Say of each indexer result what the automatic rules make of it.

        Returns what the series is missing, for the next call to reuse.
        """

        if not results:
            return series
        from tankarr.release_decision import explain_results

        if series is None:
            series = await asyncio.to_thread(monitor.series_wanted, manga_id)
        # Judging is plain computing: off the event loop, so pages still answer.
        await asyncio.to_thread(
            explain_results, results, series, torrents.settings, **slot
        )
        return series

    @app.post("/api/manga/{manga_id}/chapters/search")
    async def search_chapter_releases(manga_id: str, request: ChapterSearchRequest):
        """Search one canonical chapter slot without grabbing any result."""

        if request.chapter is None and request.volume is None:
            raise HTTPException(
                status_code=400, detail="A chapter or volume number is required"
            )
        try:
            service.assert_mutations_allowed()
            manga = database.get_manga(manga_id)
            # Manual search reads the index as it is: the mapped sources were
            # refreshed by the monitor (or the toolbar Refresh). Re-querying
            # every source here took minutes on long works; only the torrent
            # indexers are searched live.
            direct = {
                "sources": [
                    {
                        "provider": str(mapping.get("provider") or ""),
                        "label": str(
                            mapping.get("source_name") or mapping.get("provider") or ""
                        ),
                        "state": "matched",
                        "provider_manga_id": str(
                            mapping.get("provider_manga_id") or ""
                        ),
                        "title": mapping.get("title"),
                        "confidence": mapping.get("match_confidence"),
                        "reason": mapping.get("match_reason"),
                        "error": mapping.get("last_error"),
                    }
                    for mapping in database.list_release_sources(manga_id)
                ]
            }
            origin_status = {
                "provider": str(manga.get("provider") or "local"),
                "label": str(
                    manga.get("source_name") or manga.get("provider") or "Local"
                ),
                "state": "matched",
                "provider_manga_id": manga_id,
                "title": manga["title"],
                "confidence": 1.0,
                "reason": "Indexed releases",
            }
            direct_releases = release_sources.releases_for_slot(
                manga_id, chapter=request.chapter, volume=request.volume
            )
            from tankarr.release_decision import _title_leads, search_years
            from tankarr.release_kind import title_matches_release
            from tankarr.slot_history import hinted_volumes
            from tankarr.torrent_utils import (
                already_answered,
                bare_run_title,
                build_slot_search_queries,
                cap_per_protocol,
            )

            series_metadata = database.get_series_metadata(manga_id) or {}
            titles = await asyncio.to_thread(monitor._hunt_titles, manga)
            comic, year, _ = monitor._comic_run(manga, series_metadata.get("data"))
            issue_dates = await asyncio.to_thread(database.issue_dates, manga_id)
            query, fallback_queries = build_slot_search_queries(
                str(manga["title"]),
                chapter=request.chapter,
                volume=request.volume,
                is_comic=comic,
                aliases=titles[1:],
                collected=await asyncio.to_thread(database.is_collected_run, manga_id),
                years=search_years(
                    request.chapter, str(manga["title"]), year, issue_dates
                ),
            )
            slot = {"chapter": request.chapter, "volume": request.volume}
            series = None
            torrent_result: dict = {
                "provider": "aggregate",
                "providers": {},
                "errors": [],
                "query": query,
                "discarded": {},
                "results": [],
            }
            # Internet Archive is a release source of its own: a comic added
            # by hand is searched there with Prowlarr off as well.
            if manga["preferred_language"] == "en" and (
                (prowlarr.enabled and prowlarr.configured) or torrents.direct_available
            ):
                try:
                    torrent_result = await torrents.search(
                        manga_id, query, limit=SLOT_SEARCH_LIMIT
                    )
                    answers: dict[str, int | None] = {}

                    def note(asked: str, answer: dict) -> None:
                        if comic and not answer.get("errors"):
                            answers[asked] = answer.get("received")

                    note(query, torrent_result)

                    def fills_slot(item: dict) -> bool:
                        if request.chapter is None:
                            wanted = canonical_number(request.volume)
                            held = hinted_volumes(item.get("volume"))
                            return wanted in map(str, held) and any(
                                _title_leads(title, str(item.get("title") or ""))
                                and title_matches_release(
                                    title, str(item.get("title") or "")
                                )
                                for title in map(bare_run_title, titles)
                            )
                        found = str(item.get("chapter") or "").strip()
                        number = canonical_number(found)
                        return found.casefold() == (
                            str(request.chapter).strip().casefold()
                        ) or bool(
                            number and number == canonical_number(request.chapter)
                        )

                    def accepted(item: dict) -> bool:
                        return bool(item["decision"]["accepted"])

                    # A release of this slot that cannot be taken, one without
                    # seeders for instance, does not end the search.
                    series = await explain_search(
                        manga_id, torrent_result["results"], **slot
                    )
                    if fallback_queries and not any(
                        map(accepted, torrent_result["results"])
                    ):
                        used_fallbacks: list[str] = []
                        for fallback_query in fallback_queries:
                            if already_answered(fallback_query, answers):
                                continue
                            extra = await torrents.search(
                                manga_id, fallback_query, limit=SLOT_SEARCH_LIMIT
                            )
                            note(fallback_query, extra)
                            used_fallbacks.append(fallback_query)
                            combined = {
                                (item["provider"], item["id"]): item
                                for item in [
                                    *torrent_result["results"],
                                    *extra["results"],
                                ]
                            }
                            merged = list(combined.values())
                            series = await explain_search(
                                manga_id, merged, series=series, **slot
                            )
                            # What was asked for is not cut off by the limit.
                            merged.sort(
                                key=lambda item: (accepted(item), fills_slot(item)),
                                reverse=True,
                            )
                            torrent_result["results"] = cap_per_protocol(
                                merged, SLOT_SEARCH_LIMIT
                            )
                            discarded = Counter(torrent_result["discarded"])
                            discarded.update(extra["discarded"])
                            if cut := len(merged) - len(torrent_result["results"]):
                                discarded[DISCARD_LIMIT] += cut
                            torrent_result["discarded"] = dict(discarded)
                            torrent_result["errors"] = [
                                *torrent_result["errors"],
                                *extra["errors"],
                            ]
                            torrent_result["providers"] = {
                                name: int(torrent_result["providers"].get(name, 0))
                                + int(extra["providers"].get(name, 0))
                                for name in {
                                    *torrent_result["providers"],
                                    *extra["providers"],
                                }
                            }
                            if any(map(accepted, merged)):
                                break
                        if used_fallbacks:
                            torrent_result["query"] = (
                                f"{query} · fallback {', '.join(used_fallbacks)}"
                            )
                except Exception as exc:  # noqa: BLE001 - direct results remain usable
                    torrent_result["errors"].append(
                        {
                            "provider": "torrent",
                            "error": failure_text(exc)[:500],
                        }
                    )
            from tankarr.release_upgrade import slot_owner
            from tankarr.selection import explain_releases

            direct_releases = explain_releases(database, manga_id, direct_releases)
            await explain_search(
                manga_id, torrent_result["results"], series=series, **slot
            )
            owned, replaceable = slot_owner(
                await asyncio.to_thread(database.list_all_chapters, manga_id), **slot
            )
            return {
                "manga_id": manga_id,
                "chapter": request.chapter,
                "volume": request.volume,
                "owned": owned,
                "replaceable": replaceable is not None,
                "direct_releases": direct_releases,
                "direct_sources": [origin_status, *direct["sources"]],
                "torrent": torrent_result,
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Chapter release search failed: {exc}"
            ) from exc

    @app.post("/api/manga/{manga_id}/chapters/search/automatic")
    async def automatic_search_chapter(manga_id: str, request: ChapterSearchRequest):
        """Queue the best verified release for one canonical chapter slot."""

        if request.chapter is None and request.volume is None:
            raise HTTPException(
                status_code=400, detail="A chapter or volume number is required"
            )
        try:
            service.assert_mutations_allowed()
            manga = database.get_manga(manga_id)
            direct_releases = release_sources.releases_for_slot(
                manga_id, chapter=request.chapter, volume=request.volume
            )
            response = {
                "manga_id": manga_id,
                "chapter": request.chapter,
                "volume": request.volume,
                "state": "no_match",
                "queued": 0,
                "grabbed": 0,
                "message": "No verified automatic match was found. Use Interactive Search to review every result.",
                "errors": [],
            }
            if any(release.get("downloaded") for release in direct_releases):
                response.update(
                    state="downloaded",
                    message="This chapter is already in the library.",
                )
                return response
            if database.enforce_complete_volumes and request.chapter is not None:
                response.update(
                    state="volumes_only",
                    message=(
                        f"{VOLUMES_ONLY_POLICY} is enabled in Settings: a chapter "
                        "is never downloaded on its own. Its volume stays Wanted "
                        "until a complete volume is offered."
                    ),
                )
                return response

            direct_ids = [str(release["id"]) for release in direct_releases]
            preferred = (
                database.preferred_missing_releases(manga_id, direct_ids)
                if direct_ids
                else []
            )
            active = next(
                (release for release in preferred if release.get("queue_status")),
                None,
            )
            if active is not None:
                response.update(
                    state="already_queued",
                    message=f"This chapter is already {str(active['queue_status']).replace('_', ' ')}.",
                )
                return response
            if preferred and all(release.get("blocked") for release in preferred):
                response.update(
                    state="blocked",
                    message="Every verified release is blocked after a previous failure. Use Interactive Search or retry it from History.",
                )
                return response
            if preferred:
                queued = await monitor.queue_missing(manga_id, direct_ids)
                if queued:
                    response.update(
                        state="queued",
                        queued=queued,
                        message="The best verified direct release was queued.",
                    )
                    return response

            volumes_only = database.enforce_complete_volumes
            if volumes_only:
                # Chapter releases tagged with this volume are no answer: the
                # indexers are still asked for the whole book below.
                response["message"] = (
                    "No complete volume was found, so nothing was queued and "
                    f"the volume stays Wanted ({VOLUMES_ONLY_POLICY} is enabled)."
                )
            if direct_releases and not volumes_only:
                # Three different refusals used to share one sentence, and it
                # named the one cause that was often false: a chapter every
                # source still offers, monitored throughout, was reported as
                # unmonitored. Say which of them it actually is.
                if not any(release.get("monitored") for release in direct_releases):
                    reason = (
                        "This chapter is not monitored, so it is not downloaded "
                        "automatically."
                    )
                    state = "not_monitored"
                elif not preferred:
                    reason = (
                        "No release for this chapter passed verification, so none "
                        "was chosen automatically."
                    )
                    state = "no_verified_release"
                else:
                    reason = (
                        "The queue turned down every verified release for this chapter."
                    )
                    state = "not_queued"
                response.update(
                    state=state,
                    message=f"{reason} Interactive Search is still available.",
                )
                return response

            # A comic issue is asked as the Wanted pass asks it: the indexers,
            # and Internet Archive, which keeps single issues as files.
            if (
                request.chapter is not None
                and not volumes_only
                and manga["preferred_language"] == "en"
                and is_comic(
                    manga, (database.get_series_metadata(manga_id) or {}).get("data")
                )
                and (
                    (prowlarr.enabled and prowlarr.configured)
                    or torrents.direct_available
                )
            ):
                outcome = await monitor._recover_one_chapter(
                    manga, {"chapter": request.chapter, "volume": None}
                )
                if grabbed := int(outcome.get("grabbed") or 0):
                    response.update(
                        state="queued",
                        grabbed=grabbed,
                        message="The best verified release was sent to download.",
                    )
                return response

            # Whole-volume releases can be selected from Prowlarr by the same
            # deterministic identity and coverage planner used by Wanted.
            if request.chapter is None and request.volume is not None:
                hunted = await monitor._hunt_missing_volumes(
                    {
                        "manga": {"id": manga_id, "title": manga["title"]},
                        "chapters": [
                            {
                                "chapter": None,
                                "volume": request.volume,
                                "queue_status": None,
                                "blocked": False,
                            }
                        ],
                    },
                    by_hand=True,
                )
                grabbed = len(hunted.get("grabbed") or [])
                errors = [str(error) for error in hunted.get("errors") or []]
                if grabbed:
                    response.update(
                        state="queued",
                        grabbed=grabbed,
                        message="The best verified indexer release was sent to the download client.",
                        errors=errors,
                    )
                    return response
                response["errors"] = errors
            return response
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Automatic chapter search failed: {exc}"
            ) from exc

    @app.post("/api/manga/{manga_id}/refresh")
    async def refresh_manga(manga_id: str):
        try:
            return await monitor.refresh_one(manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Refresh failed: {exc}"
            ) from exc

    @app.get("/api/manga/{manga_id}/chapters")
    async def list_chapters(
        manga_id: str, language: str | None = None, downloaded_only: bool = False
    ):
        try:
            manga = database.get_manga(manga_id)
            from tankarr.reader_index import alternate_ids, chapter_summary, indexes

            rows = database.list_chapters(
                manga_id,
                language or manga["preferred_language"],
                downloaded_only=downloaded_only,
            )
            entries = indexes(settings.data_dir)
            if downloaded_only:
                hidden = alternate_ids(rows, entries)
                rows = [r for r in rows if r["id"] not in hidden]
            for row in rows:
                chapters = chapter_summary(row, entries)
                for key in ("chapter_span", "no_chapters"):
                    if key in chapters:
                        row[key] = chapters[key]
            return rows
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc

    @app.post("/api/chapters/{chapter_id}/download", status_code=202)
    async def download_chapter(chapter_id: str, request: DownloadRequest):
        try:
            job = await service.create_manual_download_job(
                chapter_id,
                replace=request.replace,
                quality_override=request.quality_override,
            )
            if job["status"] == "queued":
                await worker.enqueue(job["id"])
            return job
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Chapter not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/manga/{manga_id}/slot-history")
    async def get_slot_history(
        manga_id: str,
        volume: str | None = Query(default=None, max_length=32),
        chapter: str | None = Query(default=None, max_length=32),
    ):
        """What was found, refused, grabbed and imported for one book or chapter."""

        from tankarr.slot_history import slot_history

        if volume is None and chapter is None:
            raise HTTPException(400, "A chapter or volume number is required")
        try:
            await run_api_blocking(database.get_manga, manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        return {
            "events": await run_api_blocking(
                slot_history, database, manga_id, volume=volume, chapter=chapter
            )
        }

    @app.get("/api/manga/{manga_id}/torrent-search")
    async def search_torrent_releases(
        manga_id: str,
        q: str | None = Query(default=None, min_length=2, max_length=200),
        limit: int = Query(default=50, ge=1, le=75),
    ):
        try:
            answer = await torrents.search(manga_id, q, limit=limit)
            await explain_search(manga_id, answer["results"])
            return answer
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Torrent search failed: {exc}"
            ) from exc

    @app.post("/api/manga/{manga_id}/torrents", status_code=202)
    async def grab_torrent_release(manga_id: str, request: TorrentGrabRequest):
        try:
            download = await torrents.grab_by_hand(
                manga_id,
                request.provider,
                request.release_id,
                chapter=request.chapter,
                volume=request.volume,
            )
            return _public_torrent_download(download, settings)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except QBitTorrentError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Unable to add torrent release: {exc}"
            ) from exc

    @app.post("/api/manga/{manga_id}/torrents/discovered", status_code=202)
    async def grab_discovered_torrent_release(
        manga_id: str, request: TorrentGrabRequest
    ):
        try:
            download = await torrents.grab_discovered(
                manga_id, request.provider, request.release_id
            )
            return _public_torrent_download(download, settings)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except QBitTorrentError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Unable to add Prowlarr release: {exc}"
            ) from exc

    @app.get("/api/torrents")
    async def list_torrent_downloads(
        manga_id: str | None = Query(default=None),
        status: list[str] | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=500),
        before_id: int | None = Query(default=None, ge=1),
    ):
        downloads = await run_api_blocking(
            database.list_torrent_downloads,
            manga_id=manga_id,
            statuses=status,
            limit=limit,
            before_id=before_id,
        )
        return [_public_torrent_download(download, settings) for download in downloads]

    @app.get("/api/torrents/foreign")
    async def list_foreign_torrents():
        """Torrents in Tankarr's qBittorrent category that it does not track."""

        try:
            return await torrents.foreign_torrents()
        except QBitTorrentError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=redact_secrets(f"Unable to read qBittorrent: {exc}"),
            ) from exc

    @app.post("/api/torrents/foreign/{info_hash}/adopt", status_code=201)
    async def adopt_foreign_torrent(info_hash: str, request: TorrentAdoptRequest):
        try:
            download = await torrents.adopt(info_hash, request.manga_id)
            return _public_torrent_download(download, settings)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except QBitTorrentError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/torrents/{download_id}/import")
    async def import_torrent_download(download_id: int, request: TorrentImportRequest):
        try:
            download = await torrents.import_now(
                download_id,
                confirm_language=request.confirm_language,
                skip_unnumbered=request.skip_unnumbered,
                selected_paths=(
                    set(request.selected_paths)
                    if request.selected_paths is not None
                    else None
                ),
                assigned={
                    book.path: {"volume": book.volume, "chapter": book.chapter}
                    for book in request.assigned or []
                }
                or None,
            )
            return _public_torrent_download(download, settings)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Torrent job not found"
            ) from exc
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"Torrent import failed: {exc}"
            ) from exc

    @app.get("/api/pending-releases")
    async def list_pending_releases():
        """Releases that wait for a better one while their delay runs."""

        return await asyncio.to_thread(pending_releases.listing)

    @app.post("/api/pending-releases/{pending_id}/grab")
    async def grab_pending_release(pending_id: int):
        try:
            job = await pending_releases.grab_now(pending_id)
        except KeyError as exc:
            raise HTTPException(404, "This release is no longer waiting") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, redact_secrets(str(exc))) from exc
        except Exception as exc:
            raise HTTPException(
                502, redact_secrets(f"Unable to grab release: {exc}")
            ) from exc
        return _public_torrent_download(job, settings)

    @app.delete("/api/pending-releases/{pending_id}", status_code=204)
    async def drop_pending_release(pending_id: int):
        try:
            pending_releases.drop(pending_id)
        except KeyError as exc:
            raise HTTPException(404, "This release is no longer waiting") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.get("/api/quality-profiles")
    async def list_quality_profiles():
        return database.list_quality_profiles()

    def store_quality_profile(profile: QualityProfile, profile_id: int | None = None):
        try:
            service.assert_mutations_allowed()
            saved = database.save_quality_profile(profile, profile_id)
        except KeyError as exc:
            raise HTTPException(404, "Quality profile not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(503, str(exc)) from exc
        return {"id": saved, **profile.model_dump()}

    @app.post("/api/quality-profiles", status_code=201)
    async def create_quality_profile(profile: QualityProfile):
        return store_quality_profile(profile)

    @app.put("/api/quality-profiles/{profile_id}")
    async def update_quality_profile(profile_id: int, profile: QualityProfile):
        return store_quality_profile(profile, profile_id)

    @app.delete("/api/quality-profiles/{profile_id}", status_code=204)
    async def delete_quality_profile(profile_id: int):
        try:
            service.assert_mutations_allowed()
            database.delete_quality_profile(profile_id)
        except KeyError as exc:
            raise HTTPException(404, "Quality profile not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.get("/api/release-blocklist")
    async def list_release_blocklist():
        """Releases automatic searches skip after a failed download."""

        return torrents.release_blocklist()

    @app.delete("/api/release-blocklist")
    async def clear_release_blocklist():
        try:
            return {"removed": torrents.clear_release_blocklist()}
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.delete("/api/release-blocklist/{info_hash}", status_code=204)
    async def remove_release_block(info_hash: str):
        try:
            torrents.unblock_release(info_hash)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Release is not blocklisted"
            ) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/torrents/{download_id}/retry")
    async def retry_torrent_download(download_id: int):
        try:
            return _public_torrent_download(await torrents.retry(download_id), settings)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Torrent job not found"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Torrent retry failed: {exc}"
            ) from exc

    @app.get("/api/torrents/{download_id}/contents")
    async def list_torrent_contents(download_id: int):
        """The files in a completed release, for the operator to choose from."""

        try:
            return await torrents.contents(download_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Torrent job not found"
            ) from exc
        except (ValueError, FileNotFoundError, TorrentImportAmbiguous) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (QBitTorrentError, SABnzbdError, httpx.HTTPError) as exc:
            raise HTTPException(
                status_code=502,
                detail=redact_secrets(f"Unable to read the download client: {exc}"),
            ) from exc

    @app.delete("/api/torrents/{download_id}")
    async def discard_torrent_download(
        download_id: int, delete_files: bool = Query(default=True)
    ):
        try:
            return await torrents.discard(download_id, delete_files=delete_files)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Torrent job not found"
            ) from exc
        except QBitTorrentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/jobs")
    async def list_jobs(
        limit: int = Query(default=100, ge=1, le=500),
        status: list[str] | None = Query(default=None),
        manga_id: str | None = Query(default=None),
    ):
        return await run_api_blocking(
            database.list_jobs, limit, status, manga_id=manga_id
        )

    @app.get("/api/history")
    async def list_history(
        state: Literal["completed", "failed"] | None = None,
        q: str = Query(default="", max_length=200),
        sort: Literal["updated", "series", "item", "state"] = "updated",
        descending: bool = True,
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ):
        history = await run_api_blocking(
            database.list_history,
            state=state,
            query=q,
            sort=sort,
            descending=descending,
            limit=limit,
            offset=offset,
        )
        for record in history["records"]:
            if record["kind"] == "torrent":
                record["torrent"] = _public_torrent_download(
                    record["torrent"], settings
                )
        return history

    @app.post("/api/jobs/prune-duplicates")
    async def prune_duplicate_jobs():
        return {"removed": database.prune_duplicate_queued_jobs()}

    @app.get("/api/reviews")
    async def list_reviews():
        return [_public_match_review(item) for item in database.list_match_reviews()]

    @app.post("/api/reviews/{review_id}/accept")
    async def accept_review(review_id: int):
        """A human confirms a near-miss: map the source or grab the release."""

        reviews = {item["id"]: item for item in database.list_match_reviews()}
        review = reviews.get(review_id)
        if review is None:
            raise HTTPException(status_code=404, detail="Review not found")
        if review["kind"] == "source":
            request = AddReleaseSourceRequest(
                provider=str(review["provider"]),
                provider_manga_id=str(
                    review["payload"].get("provider_manga_id") or review["candidate_id"]
                ),
            )
            result = await add_release_source(str(review["manga_id"]), request)
        else:
            payload = dict(review["payload"] or {})
            payload.setdefault("id", review["candidate_id"])
            try:
                grabbed = await torrents.grab_known_release(
                    str(review["manga_id"]), payload
                )
            except ValueError as exc:
                # The release is no longer offered: give the reason.
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            result = _public_torrent_download(grabbed, settings)
        database.resolve_match_review(review_id, "accepted")
        return {"review": review_id, "resolution": "accepted", "result": result}

    @app.post("/api/reviews/{review_id}/reject")
    async def reject_review(review_id: int):
        try:
            return database.resolve_match_review(review_id, "rejected")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Review not found") from exc

    @app.post("/api/system/alerts/{key}/dismiss")
    async def dismiss_alert(key: str, request: DismissAlertRequest, user: CurrentUser):
        """Acknowledge one alert; it returns if what it reports changes."""

        database.dismiss_alert(key, request.signature, user_id=user.user_id)
        return {"key": key, "dismissed": True}

    @app.post("/api/jobs/prune-recovered")
    async def prune_recovered_jobs():
        """Forget failed downloads whose chapter arrived from another source."""

        return {"forgotten": await run_api_blocking(database.prune_recovered_failures)}

    @app.get("/api/jobs/summary")
    async def jobs_summary():
        def render() -> dict[str, Any]:
            counts = database.job_status_counts()
            active = sum(
                counts.get(status, 0)
                for status in (
                    "queued",
                    "running",
                    "downloading",
                    "packaging",
                    "importing",
                )
            )
            return {
                "counts": counts,
                "active": active,
                "series": database.job_series_summary(),
            }

        return await run_api_blocking(render)

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: int):
        try:
            return database.get_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc

    @app.post("/api/jobs/{job_id}/retry")
    async def retry_job(job_id: int, override_quality: bool = Query(default=False)):
        try:
            service.assert_mutations_allowed()
            job = database.retry_job(job_id, quality_override=override_quality)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await worker.enqueue(job["id"])
        return job

    @app.post("/api/jobs/cancel")
    async def cancel_jobs(request: CancelJobsRequest):
        removed: list[dict] = []
        failed: list[dict[str, object]] = []
        for job_id in dict.fromkeys(request.job_ids):
            try:
                removed.append(await worker.remove(job_id))
            except KeyError:
                failed.append({"id": job_id, "error": "Job not found"})
            except ValueError as exc:
                failed.append({"id": job_id, "error": str(exc)})
        return {"removed": removed, "failed": failed}

    @app.delete("/api/jobs/{job_id}")
    async def delete_job(job_id: int):
        try:
            return await worker.remove(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/wanted")
    async def list_wanted(
        request: Request,
        compact: bool = False,
        fresh: bool = False,
        cached: bool = False,
    ):
        previous = wanted_cache["compact_payload" if compact else "payload"]
        if cached and not fresh and previous is not None:
            payload = previous
            schedule_wanted_refresh()
        else:
            payload = await cached_wanted_payload(compact=compact, fresh=fresh)
        # Wanted can be a multi-megabyte snapshot. A stable validator lets the
        # paint-first request and its idle freshness check share one parsed JS
        # object when nothing changed, instead of transferring and decoding it
        # twice. Hash the cached bytes so stale-while-revalidate responses keep
        # the validator of the exact snapshot they actually serve.
        return await snapshot_response(
            "wanted-compact" if compact else "wanted", payload, request
        )

    @app.get("/api/calendar")
    async def release_calendar(start: date, end: date):
        """Dated volumes of the library between two days, both included."""

        if not 0 <= (end - start).days <= 366:
            raise HTTPException(
                status_code=422, detail="Choose a period of one year at most"
            )
        return await calendar_between(start, end)

    async def calendar_between(start: date, end: date) -> list[dict[str, Any]]:
        wanted = json.loads(await cached_wanted_payload(compact=True, fresh=False))
        return await asyncio.to_thread(calendar_entries, database, start, end, wanted)

    @app.get(CALENDAR_FEED_PATH)
    async def calendar_feed():
        """The release dates for a calendar application, by the feed's own key."""

        if authentication.calendar_feed_key.read() is None:
            raise HTTPException(status_code=404, detail="The calendar feed is off")
        today = today_utc()
        entries = await calendar_between(
            today - timedelta(days=90), today + timedelta(days=365)
        )
        return Response(
            icalendar(entries),
            media_type="text/calendar; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    def calendar_feed_response(key: str | None) -> JSONResponse:
        return JSONResponse({"key": key}, headers={"Cache-Control": "no-store"})

    @app.get("/api/calendar/feed")
    async def read_calendar_feed():
        return calendar_feed_response(
            await run_api_blocking(authentication.calendar_feed_key.read)
        )

    @app.post("/api/calendar/feed")
    async def renew_calendar_feed(request: Request):
        key = await run_api_blocking(authentication.calendar_feed_key.renew)
        logger.info("Calendar feed key set from %s", client_address(request.scope))
        return calendar_feed_response(key)

    @app.delete("/api/calendar/feed")
    async def disable_calendar_feed():
        await run_api_blocking(authentication.calendar_feed_key.delete)
        return calendar_feed_response(None)

    @app.post("/api/wanted/search")
    async def search_wanted():
        try:
            service.assert_mutations_allowed()
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return await monitor.search_wanted(trigger="manual")

    @app.get("/api/manga/{manga_id}/page-quality")
    async def page_quality_report(manga_id: str):
        """Every measured chapter of a series, worst first."""

        measured = database.page_quality(manga_id)
        return {
            "manga_id": manga_id,
            "measured": len(measured),
            "degraded": sorted(
                (
                    dict(record)
                    for record in measured.values()
                    if str(record.get("verdict")) == "degraded"
                ),
                key=lambda item: int(item.get("normalized_height") or 0),
            ),
        }

    @app.get("/api/manga/{manga_id}/content-alignment")
    async def content_alignment_report(manga_id: str):
        """What the pages say about each chapter file and the books."""
        try:
            database.get_manga(manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown series") from exc
        rows = database.content_alignment(manga_id)
        return {
            "manga_id": manga_id,
            "chapters": sorted(rows.values(), key=lambda r: str(r.get("chapter_id"))),
        }

    @app.post("/api/manga/{manga_id}/content-alignment")
    async def align_content_now(manga_id: str):
        """Read this series' shelf now instead of waiting for the sweep."""
        try:
            database.get_manga(manga_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown series") from exc
        outcome = await asyncio.to_thread(service.align_chapter_contents, manga_id)
        rows = database.content_alignment(manga_id)
        return {
            **outcome,
            "chapters": sorted(rows.values(), key=lambda r: str(r.get("chapter_id"))),
        }

    @app.post("/api/manga/{manga_id}/page-quality/recover")
    async def recover_page_quality(manga_id: str, measure: bool = True):
        try:
            service.assert_mutations_allowed()
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if measure:
            # The background sweep may be days from this series; an operator
            # asking about it now gets it measured now.
            await service.audit_library_page_quality(
                limit=100_000, manga_ids=[manga_id]
            )
        outcome = await service.recover_degraded_chapters(manga_id)
        for item in outcome["requeued"]:
            await worker.enqueue(int(item["job_id"]))
        return outcome

    @app.get("/api/monitor/status")
    async def monitor_status():
        return monitor.status()

    def system_alerts(
        manga_list: list[dict[str, Any]],
        jobs: list[dict[str, Any]],
        metadata_status: dict[str, Any] | None = None,
        release_sources: list[dict[str, Any]] | None = None,
        *,
        user_id: int,
    ) -> list[dict[str, Any]]:
        """Faults only a person can fix, worst first.

        Failed downloads are retried by the worker and listed in History;
        near-miss matches are refused by the rules and kept as history;
        catalogue counts beyond the numbering and imports without a catalogue
        identity show on the series page. None of them is an alert.
        """

        alerts: list[dict[str, Any]] = []
        dismissed = database.dismissed_alerts(user_id=user_id)
        fault = service.local_fault()
        if fault:
            alerts.append(
                {
                    "level": "danger",
                    "key": "local_fault",
                    "title": "Downloads wait for a fault on this host",
                    "detail": (
                        f"{fault['detail']}. Queued downloads are kept and start "
                        "again by themselves once this is fixed."
                    ),
                    "href": "#/activity",
                    # A new outage shows again after an earlier one was dismissed.
                    "signature": f"{fault['since']}",
                }
            )
        task = worker.task
        if task is not None and task.done():
            # The worker ended: nothing queued downloads until a restart.
            stopped = worker.status()
            alerts.append(
                {
                    "level": "danger",
                    "key": "download_worker",
                    "title": "The download worker stopped",
                    "detail": (
                        (
                            f"{redact_secrets(stopped['error'])}. "
                            if stopped["error"]
                            else ""
                        )
                        + "Queued downloads wait until Tankarr is restarted."
                    ),
                    "href": "#/activity",
                    "signature": str(stopped["error"] or "stopped"),
                }
            )
        started = torrents.pass_started_at
        if started and datetime.now(UTC) - started > SLOW_IMPORT_PASS:
            waiting = database.count_torrent_downloads(statuses=POLLABLE_STATUSES)
            alerts.append(
                {
                    "level": "warn",
                    "key": "imports_wait",
                    "title": f"{waiting} downloads wait for the imports before them",
                    "detail": (
                        "Finished downloads are imported one after the other, and "
                        f"the current pass began at {started:%H:%M} UTC. A very "
                        "large book can take this long. If it does not end, look "
                        "in the log and restart Tankarr; nothing is lost."
                    ),
                    "href": "#/activity",
                    "signature": started.isoformat(),
                }
            )
        # An individual source failure feeds ranking and retries. Only a
        # persistent outage of every source for work still Wanted is actionable.
        sources = (
            release_sources
            if release_sources is not None
            else database.list_all_release_sources()
        )
        outages = source_outages(manga_list, sources, providers)
        if outages:
            revision = database.wanted_revision()
            if wanted_alert_cache.get("revision") != revision:
                wanted_alert_cache["ids"] = {
                    str(entry["manga"]["id"]) for entry in service.list_wanted()
                }
                wanted_alert_cache["revision"] = revision
            wanted_ids = wanted_alert_cache["ids"]
            outages = [item for item in outages if str(item["id"]) in wanted_ids]
        if outages:
            alerts.append(
                {
                    "level": "warn",
                    "key": "sources",
                    "title": f"{len(outages)} Wanted series without a working source for over 24 hours",
                    "detail": ", ".join(sorted(str(item["title"]) for item in outages))[
                        :200
                    ],
                    "href": "#/wanted",
                }
            )
        # Files on disk that no Tankarr release claims: the library and the
        # reader must always show the same thing.
        try:
            orphans = service.library_orphans_summary(refresh=False)
        except Exception:  # noqa: BLE001 - a scan failure is not an alert
            orphans = {"count": 0, "folders": []}
        if orphans.get("count"):
            names = ", ".join(item["folder"] for item in orphans["folders"])
            alerts.append(
                {
                    "level": "warn",
                    "key": "library_orphans",
                    "title": (
                        f"{orphans['count']} library file"
                        f"{'s' if orphans['count'] != 1 else ''} Tankarr does not track"
                    ),
                    "detail": (
                        "The reader still serves them. They are left from a series "
                        f"deleted without its files: {names}"[:400]
                    ),
                    "href": "#/system",
                }
            )
        # Torrents in Tankarr's category that Tankarr never added are left
        # alone by the orphan sweep; only a person can move or remove them.
        sweep = torrents.last_orphan_sweep or {}
        if sweep.get("foreign"):
            count = int(sweep["foreign"])
            alerts.append(
                {
                    "level": "info",
                    "key": "foreign_torrents",
                    "title": (
                        f"{count} torrent{'s' if count != 1 else ''} in the "
                        f"{settings.qbittorrent_category!r} category that Tankarr "
                        "did not add"
                    ),
                    "detail": (
                        "They are never removed by Tankarr. Adopt them into a "
                        "series under Activity, or move them to another category "
                        "or delete them in qBittorrent: "
                        + ", ".join(sweep.get("foreign_names") or [])
                    )[:400],
                    "href": "#/activity",
                }
            )
        folders = service.roots.listing()[1:] if service.roots.additional() else []
        alerts.extend(
            {
                "level": "danger",
                "key": f"library_folder_{folder['id']}",
                "title": f"Library folder {folder['label']} is not available",
                "detail": (
                    f"{folder['reason']}. Its {folder['series']} series are left "
                    "untouched until it is back."
                ),
                "href": "#/settings?tab=general",
            }
            for folder in folders
            if not folder["available"]
        )
        for name, path in (
            ("library", settings.library_dir),
            ("config", settings.data_dir),
            *(
                (folder["label"], Path(folder["path"]))
                for folder in folders
                if folder["available"]
            ),
        ):
            try:
                usage = shutil.disk_usage(path)
                if usage.total and usage.free / usage.total < 0.05:
                    alerts.append(
                        {
                            "level": "danger",
                            "key": f"disk_{name}",
                            "title": f"{name.title()} storage below 5% free",
                            "detail": f"{usage.free // (1024**3)} GiB free of {usage.total // (1024**3)} GiB at {path}",
                        }
                    )
            except OSError:
                pass
        suwayomi_activity = (
            suwayomi_runtime.activity() if settings.suwayomi_managed else ""
        )
        if (
            settings.suwayomi_managed
            and suwayomi_runtime.installed()
            and (
                suwayomi_activity == "crashed"
                or (
                    suwayomi_activity == "stopped"
                    and settings.suwayomi_idle_shutdown_minutes <= 0
                )
            )
        ):
            alerts.append(
                {
                    "level": "danger",
                    "key": "suwayomi",
                    "title": "Suwayomi runtime is not running",
                    "detail": suwayomi_runtime.last_error
                    or "Start it from System → Suwayomi.",
                    "href": "#/system",
                }
            )
        if (
            settings.suwayomi_managed
            and suwayomi_runtime.installed()
            and not settings.suwayomi_extension_store
        ):
            alerts.append(
                {
                    "level": "warn",
                    "key": "suwayomi_extension_store",
                    "title": "No extension repository configured",
                    "detail": "Suwayomi has no repository to install sources "
                    "from. Enter one under Settings → Sources → Suwayomi.",
                    "href": "#/settings?tab=sources",
                }
            )
        catalogue_state = getattr(monitor, "suwayomi_catalogue_status", None)
        if isinstance(catalogue_state, dict):
            for key, title, kind in (
                (
                    "suwayomi_catalogue",
                    "Suwayomi catalogue cleanup failed",
                    "cleanup",
                ),
                (
                    "suwayomi_catalogue_compact",
                    "Suwayomi catalogue compact failed",
                    "compact",
                ),
            ):
                message = catalogue_failure_message(catalogue_state.get(kind))
                if not message:
                    continue
                alerts.append(
                    {
                        "level": "danger",
                        "key": key,
                        "title": title,
                        "detail": message,
                        "href": "#/system",
                        "signature": f"{title}: {message}",
                    }
                )
        challenged = challenged_sources(sources)
        if challenged:
            alerts.append(
                {
                    "level": "info",
                    "key": "challenged_sources",
                    "title": f"{len(challenged)} source(s) behind an anti-bot challenge",
                    "detail": "Unreadable from this host and ranked last: "
                    + ", ".join(challenged)[:160],
                }
            )
        metadata_state = metadata_status
        if metadata_state is None:
            metadata_state = cached_metadata_status()
        if isinstance(metadata_state, dict) and metadata_state.get("last_cycle_error"):
            alerts.append(
                {
                    "level": "warn",
                    "key": "metadata",
                    "title": "Metadata refresh reported errors",
                    "detail": str(metadata_state.get("last_cycle_error"))[:200],
                }
            )
        update = updates.status()
        if update.get("update_available"):
            alert = {
                "level": "info",
                "key": "update_available",
                "title": f"Tankarr {update['latest']} is available",
                "detail": (
                    f"This installation runs {update['current']}. Pull the new "
                    "image and restart the container; the release notes say "
                    "what changed."
                ),
            }
            if update.get("url"):
                alert["href"] = str(update["url"])
            alerts.append(alert)
        order = {"danger": 0, "warn": 1, "info": 2}
        alerts.sort(key=lambda item: order.get(item["level"], 3))
        # An acknowledged alert stays hidden until its own content changes,
        # so dismissing "12 failed downloads" does not hide the thirteenth.
        for alert in alerts:
            alert.setdefault("signature", str(alert.get("title") or alert["key"]))
        return [
            alert
            for alert in alerts
            if dismissed.get(str(alert["key"])) != alert["signature"]
        ]

    wanted_alert_cache: dict[str, Any] = {"revision": None, "ids": frozenset()}

    @app.get("/api/system/status")
    async def system_status(user: CurrentUser):
        def render() -> dict[str, Any]:
            def disk(path: Path) -> dict:
                try:
                    usage = shutil.disk_usage(path)
                    return {
                        "path": str(path),
                        "total": usage.total,
                        "free": usage.free,
                        "used": usage.total - usage.free,
                    }
                except OSError:
                    return {
                        "path": str(path),
                        "total": None,
                        "free": None,
                        "used": None,
                    }

            # Counts, coverage and alert rows are the last background
            # snapshot. This request does not scan chapters or jobs, including
            # the first call after startup.
            snap = status_snapshot_view()
            metadata_state = (
                metadata.status(coverage=snap["coverage"])
                if hasattr(metadata, "status")
                else {}
            )
            return {
                "version": __version__,
                "update": updates.status(),
                "python": platform.python_version(),
                "platform": platform.platform(),
                "started_at": started_at,
                "database_path": str(settings.database_path),
                "database_size": (
                    settings.database_path.stat().st_size
                    if settings.database_path.exists()
                    else 0
                ),
                "storage": {
                    "data": disk(settings.data_dir),
                    "library": disk(settings.library_dir),
                },
                "totals": {
                    "series": snap["manga"]["series"],
                    "monitored": snap["manga"]["monitored"],
                    "chapters": snap["chapters"]["chapters"],
                    "downloaded": snap["chapters"]["downloaded"],
                    "jobs": snap["jobs"]["jobs"],
                    "failed_jobs": snap["jobs"]["failed"],
                },
                "providers": [
                    {
                        "name": item.name,
                        "label": item.label,
                        "search_mode": item.search_mode,
                    }
                    for item in providers.values()
                ],
                "alerts": system_alerts(
                    snap["alert_rows"],
                    [],
                    metadata_state,
                    snap["release_sources"],
                    user_id=user.user_id,
                ),
                "library_alignment": reader_alignment_status(),
                "suwayomi": (
                    {
                        **_suwayomi_runtime_status(),
                        "maintenance": suwayomi_maintenance,
                        "challenged_sources": challenged_sources(
                            snap["release_sources"]
                        ),
                    }
                    if settings.suwayomi_managed
                    else None
                ),
                "komga_refresh": service.komga_refresh_status(),
                "ntfy_configured": service.notifier.configured,
                "notifications": service.notifier.configured_channels(),
                "monitor": monitor.status(),
                "metadata": metadata_state,
                "torrents": torrents.status(),
                "library": service.library_status(),
                "backups": _list_backups(),
            }

        return await run_api_blocking(render)

    @app.post("/api/system/komga/refresh")
    async def refresh_komga_now():
        if not service.komga_refresh_status()["enabled"]:
            raise HTTPException(status_code=409, detail="Komga is not configured")
        result = await service.refresh_komga_library(reason="manual")
        if not result.get("ready"):
            raise HTTPException(status_code=502, detail=result)
        return result

    backup_lock = asyncio.Lock()

    def _list_backups() -> list[dict]:
        return backups.list(limit=settings.backup_retention_count)

    @app.get("/api/system/logs")
    async def list_system_logs():
        return {
            "level": settings.log_level,
            "directory": str(log_directory(settings)),
            "files": await run_api_blocking(log_files, settings),
        }

    @app.get("/api/system/logs/tail")
    async def tail_system_log(
        lines: int = Query(default=200, ge=1, le=2000),
        level: str | None = Query(default=None, max_length=10),
    ):
        try:
            minimum = normalize_log_level(level) if level else None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"lines": await run_api_blocking(tail_log, settings, lines, minimum)}

    @app.get("/api/system/logs/{name}/download")
    async def download_system_log(name: str):
        # Only the names the listing shows: no path can reach outside the folder.
        known = {item["name"] for item in await run_api_blocking(log_files, settings)}
        path = log_directory(settings) / name
        if name not in known or not path.is_file():
            raise HTTPException(status_code=404, detail="Unknown log file")
        return StreamingResponse(
            read_log(path),
            media_type="text/plain; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="{name}"',
            },
        )

    @app.post("/api/system/backup")
    async def backup_database():
        """Verified private control-plane backup; library media stay separate."""

        try:
            async with backup_lock:
                return await asyncio.to_thread(backups.create)
        except (sqlite3.Error, OSError, ValueError, TimeoutError) as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Backup failed ({type(exc).__name__}); check storage and permissions",
            ) from exc

    @app.post("/api/system/backups/{name}/verify")
    async def verify_backup(name: str):
        try:
            async with backup_lock:
                return await asyncio.to_thread(backups.verify, name)
        except (ValueError, OSError, sqlite3.Error, zipfile.BadZipFile) as exc:
            raise HTTPException(409, "Backup is missing or failed validation") from exc

    @app.get("/api/system/backups/{name}/download")
    async def download_backup(name: str):
        # Bundles contain credentials, the first administrator's login too:
        # nobody else may download one (route_policies.py), and never
        # attach their contents to the redacted diagnostics export.
        try:
            path = backups.export_path(name)
        except (ValueError, OSError) as exc:
            raise HTTPException(404, "Backup not found") from exc
        return FileResponse(
            path,
            filename=path.name,
            media_type="application/zip",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/providers/status")
    async def providers_status():
        """Probe each provider using its own lightweight health contract."""

        async def probe(item):
            loop = asyncio.get_running_loop()
            start = loop.time()
            try:
                details = await asyncio.wait_for(item.healthcheck(), timeout=30)
                result = {
                    "name": item.name,
                    "label": item.label,
                    "search_mode": item.search_mode,
                    "ok": True,
                    "latency_ms": round((loop.time() - start) * 1000),
                }
                if isinstance(details, dict):
                    result.update(
                        {
                            key: value
                            for key, value in details.items()
                            if key not in result and key != "ok"
                        }
                    )
                return result
            except Exception as exc:  # noqa: BLE001 - probe failures are data
                return {
                    "name": item.name,
                    "label": item.label,
                    "search_mode": item.search_mode,
                    "ok": False,
                    "latency_ms": None,
                    "error": failure_text(exc)[:200],
                }

        return await asyncio.gather(*(probe(item) for item in providers.values()))

    @app.get("/api/settings")
    async def get_app_settings():
        return settings_view(settings, database)

    reader_fields = {
        "reader_kind",
        "reader_url",
        "reader_internal_url",
        "reader_api_key",
        "reader_username",
        "reader_password",
        "reader_library_path",
    }

    @app.put("/api/settings")
    async def put_app_settings(changes: dict[str, object], user: CurrentUser):
        if user.user_id != OWNER_ID and any(
            name.startswith("auth_") for name in changes
        ):
            raise HTTPException(
                403, "Only the first administrator can change how people sign in"
            )
        username = changes.get("auth_username")
        if (
            username is not None
            and username != settings.auth_username
            and users.name_taken(str(username))
        ):
            raise HTTPException(409, "Another user has this name")
        metadata_was_enabled = settings.metadata_enabled
        monitor_was_enabled = settings.monitor_enabled
        try:
            applied = update_settings(settings, database, _with_komga_link(changes))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        refresh = None
        if "log_level" in applied:
            apply_log_level(settings)
        if settings.metadata_enabled and not metadata_was_enabled:
            refresh = metadata.start_bulk_refresh(force=True)
        if {
            "provider_priority",
            "source_priority_fresh",
            "source_priority_backfill",
            "release_preference_profile",
        } & set(applied):
            database.provider_priority = settings.provider_priority_order
            database.source_ranking = settings.source_ranking
        if "enforce_complete_volumes" in applied:
            database.enforce_complete_volumes = settings.enforce_complete_volumes
        monitor_fields = {
            "monitor_enabled",
            "monitor_interval_seconds",
            "wanted_search_enabled",
            "wanted_search_interval_seconds",
        }
        if monitor_fields.intersection(applied):
            if monitor_was_enabled or monitor.task is not None:
                await monitor.stop()
            if settings.monitor_enabled:
                await monitor.start()
        if any(
            field.startswith(("feed_sync_", "prowlarr_")) or field == "monitor_enabled"
            for field in applied
        ):
            await feed_sync.stop()
            await feed_sync.start()
        if {"failed_download_retry_enabled", "monitor_enabled"} & set(applied):
            await failed_retry.stop()
            await failed_retry.start()
        if "monitor_enabled" in applied:
            await pending_releases.stop()
            await pending_releases.start()
        provider_fields = {
            "suwayomi_enabled",
            "suwayomi_url",
            "suwayomi_username",
            "suwayomi_password",
            "suwayomi_language",
            "suwayomi_source_ids",
            "suwayomi_mode",
        }
        runtime_fields = {
            "suwayomi_managed_heap_mb",
            "suwayomi_auto_install_official",
            "suwayomi_extension_store",
            "auth_username",
            "auth_password",
        }
        if runtime_fields.intersection(applied) or "suwayomi_mode" in applied:
            changed = suwayomi_runtime.configure(
                heap_mb=settings.suwayomi_managed_heap_mb,
                credentials=settings.suwayomi_managed_credentials,
                extension_store=settings.suwayomi_extension_store or None,
            )
            if not settings.suwayomi_managed:
                if suwayomi_runtime.running:
                    await suwayomi_runtime.stop()
            elif suwayomi_runtime.installed() and changed and suwayomi_runtime.running:
                await suwayomi_runtime.stop()
                asyncio.create_task(
                    start_managed_suwayomi(), name="tankarr-suwayomi-restart"
                )
            elif (
                suwayomi_runtime.installed()
                and settings.suwayomi_idle_shutdown_minutes <= 0
                and not suwayomi_runtime.running
            ):
                asyncio.create_task(
                    start_managed_suwayomi(), name="tankarr-suwayomi-restart"
                )
        if provider_fields.intersection(applied):
            async with provider_reload_lock:
                retired, discarded = replace_configurable_providers(providers, settings)
                bind_suwayomi_hooks()
                if {"suwayomi_mode", "suwayomi_url"} & set(applied):
                    retire_stale_suwayomi_identities()
                # Retired adapters may still belong to an in-flight chapter
                # job. Keep them alive until shutdown; unused replacement core
                # adapters can be closed immediately.
                retired_providers.extend(retired)
                for item in discarded:
                    await item.aclose()
        komga_fields = {
            "komga_link_enabled",
            "komga_url",
            "komga_internal_url",
            "komga_library_id",
            "komga_auth_method",
            "komga_api_key",
            "komga_username",
            "komga_password",
        }
        reader_sync = None
        if komga_fields.intersection(applied):
            if settings.komga_link_enabled:
                service.komga = komga_links
                metadata.set_komga(komga_links)

                async def synchronize_reader() -> None:
                    alignment = await service.reconcile_komga_library()
                    if alignment.get("ready"):
                        alignment["metadata_sync"] = await metadata.sync_all_to_komga(
                            force=True
                        )
                        service.last_komga_library_alignment = alignment

                task = asyncio.create_task(
                    synchronize_reader(), name="tankarr-komga-full-sync"
                )
                discovery_tasks.add(task)
                task.add_done_callback(discovery_tasks.discard)
                reader_sync = {"started": True, "force": True}
            else:
                service.komga = managed_library_reader()
                metadata.set_komga(managed_metadata_reader(service.komga))
                reader_sync = {"started": False, "disabled": True}
        elif reader_fields.intersection(applied) and not settings.komga_link_enabled:
            # Stump/Grimmory credentials or the reader kind changed: rebuild the
            # managed reader so the next scan uses them.
            service.komga = managed_library_reader()
            metadata.set_komga(managed_metadata_reader(service.komga))
        if (
            komga_fields.intersection(applied)
            or reader_fields.intersection(applied)
            or "komga_refresh_interval_minutes" in applied
        ):
            service.reset_komga_refresh_schedule()
        return {
            "applied": applied,
            "settings": settings_view(settings, database),
            "metadata_refresh": refresh,
            "komga_sync": reader_sync,
        }

    def _with_komga_link(changes: dict[str, object]) -> dict[str, object]:
        """Komga alignment is implied by choosing Komga as the reader with an
        API key; nothing else to configure, nothing to keep in sync by hand.

        The implied settings join the same save, so all are stored or none."""

        if not reader_fields.intersection(changes):
            return changes

        def saved(name: str) -> Any:
            raw = changes.get(name, SECRET_PLACEHOLDER)
            if raw == SECRET_PLACEHOLDER:
                return getattr(settings, name)
            return coerce_setting(name, "" if raw is None else str(raw))

        url, key = saved("reader_url"), saved("reader_api_key")
        if saved("reader_kind") == "komga" and url and key:
            link: dict[str, object] = {
                "komga_url": url,
                "komga_internal_url": saved("reader_internal_url"),
                "komga_api_key": key,
                "komga_auth_method": "api_key",
                "komga_link_enabled": True,
            }
        else:
            link = {"komga_link_enabled": False}
        return {
            **changes,
            **{
                name: value
                for name, value in link.items()
                if name in changes or getattr(settings, name) != value
            },
        }

    @app.post("/api/settings/test/reader")
    async def test_reader(changes: dict[str, object] | None = None):
        allowed = {
            "reader_kind",
            "reader_url",
            "reader_internal_url",
            "reader_api_key",
            "reader_username",
            "reader_password",
            "reader_library_path",
            "reader_series_url_template",
        }
        try:
            candidate = preview_settings(settings, changes or {}, allowed=allowed)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        kind = effective_reader_kind(candidate)
        api_base = (candidate.reader_internal_url or candidate.reader_url or "").rstrip(
            "/"
        )
        try:
            async with async_client(timeout=15.0) as client:
                if kind == "none":
                    return {"ok": True, "detail": "No reader shortcut configured"}
                if kind == "tankarr":
                    return {
                        "ok": True,
                        "detail": "Tankarr built-in reader is ready; no connection or scan is required",
                    }
                if kind == "url":
                    return {
                        "ok": bool(candidate.reader_series_url_template),
                        "detail": "URL template set"
                        if candidate.reader_series_url_template
                        else None,
                        "error": None
                        if candidate.reader_series_url_template
                        else "Set a series URL template",
                    }
                if not api_base:
                    return {"ok": False, "error": "Set the reader URL"}
                if kind == "stump":
                    auth = await client.post(
                        f"{api_base}/api/v2/auth/login",
                        params={"generate_token": "true", "create_session": "false"},
                        json={
                            "username": candidate.reader_username or "",
                            "password": candidate.reader_password or "",
                        },
                    )
                    if auth.status_code in {401, 403}:
                        return {
                            "ok": False,
                            "error": "Stump rejected the username or password",
                        }
                    auth.raise_for_status()
                    token = str((auth.json() or {}).get("accessToken") or "")
                    stats = await client.post(
                        f"{api_base}/api/graphql",
                        json={"query": "{ numberOfSeries mediaCount }"},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    stats.raise_for_status()
                    data = (stats.json() or {}).get("data") or {}
                    return {
                        "ok": True,
                        "detail": f"Stump reachable · {data.get('numberOfSeries')} series, {data.get('mediaCount')} books",
                    }
                if kind == "grimmory":
                    auth = await client.post(
                        f"{api_base}/api/v1/auth/login",
                        json={
                            "username": candidate.reader_username or "",
                            "password": candidate.reader_password or "",
                        },
                    )
                    if auth.status_code in {401, 403}:
                        return {
                            "ok": False,
                            "error": "Grimmory rejected the username or password",
                        }
                    auth.raise_for_status()
                    token = str((auth.json() or {}).get("accessToken") or "")
                    if not token:
                        return {
                            "ok": False,
                            "error": "Grimmory did not return an access token",
                        }
                    libraries = await client.get(
                        f"{api_base}/api/v1/libraries",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    libraries.raise_for_status()
                    items = libraries.json() or []
                    count = len(items) if isinstance(items, list) else 0
                    return {
                        "ok": True,
                        "detail": f"Grimmory reachable · {count} librar{'y' if count == 1 else 'ies'}",
                    }
                if kind == "kavita":
                    auth = await client.post(
                        f"{api_base}/api/Plugin/authenticate",
                        params={
                            "apiKey": candidate.reader_api_key or "",
                            "pluginName": "Tankarr",
                        },
                    )
                    if auth.status_code in {401, 403}:
                        return {"ok": False, "error": "Kavita rejected the API key"}
                    auth.raise_for_status()
                    return {"ok": True, "detail": "Kavita reachable · API key accepted"}
                if kind == "komga":
                    response = await client.get(
                        f"{api_base}/api/v1/libraries",
                        headers={"X-API-Key": candidate.reader_api_key or ""},
                    )
                    if response.status_code in {401, 403}:
                        return {"ok": False, "error": "Komga rejected the API key"}
                    response.raise_for_status()
                    libraries = response.json() or []
                    return {
                        "ok": True,
                        "detail": f"Komga reachable · {len(libraries)} librar{'y' if len(libraries) == 1 else 'ies'}; Tankarr will keep it aligned automatically",
                    }
        except httpx.HTTPError as exc:
            return {"ok": False, "error": failure_text(exc)[:300]}
        return {"ok": False, "error": f"Unknown reader {kind}"}

    @app.post("/api/settings/discover/reader")
    async def discover_reader():
        return await discover_local_reader(settings)

    def _suwayomi_runtime_status() -> dict[str, Any]:
        payload = {
            **suwayomi_runtime.status(),
            "mode": settings.suwayomi_mode,
            "enabled": settings.suwayomi_enabled,
            "languages": list(settings.search_language_codes),
            "public_url": settings.suwayomi_public_url,
            "external_url": settings.suwayomi_url,
        }
        catalogue_state = getattr(monitor, "suwayomi_catalogue_status", None)
        if isinstance(catalogue_state, dict):
            cleanup_error = catalogue_failure_message(catalogue_state.get("cleanup"))
            compact_error = catalogue_failure_message(catalogue_state.get("compact"))
            if cleanup_error:
                payload["catalogue_error"] = cleanup_error
            if compact_error:
                payload["compact_error"] = compact_error
        return payload

    def _require_managed_suwayomi() -> None:
        if not settings.suwayomi_managed:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Suwayomi is in external mode; manage the server and its "
                    "extensions in your own Suwayomi instance"
                ),
            )

    def _managed_suwayomi_session():
        """Start the managed server for one request. Status does not use this."""

        if not settings.suwayomi_managed:
            return nullcontext()

        @asynccontextmanager
        async def _session():
            try:
                async with suwayomi_runtime.retain():
                    yield
            except SuwayomiRuntimeBusy as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except SuwayomiRuntimeError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

        return _session()

    async def _adopt_managed_suwayomi() -> None:
        """After a successful install, Tankarr becomes the Suwayomi owner."""

        changes: dict[str, str] = {}
        if not settings.suwayomi_managed:
            changes["suwayomi_mode"] = "managed"
        if not settings.suwayomi_enabled:
            changes["suwayomi_enabled"] = "true"
        if not changes:
            return
        update_settings(settings, database, changes)
        async with provider_reload_lock:
            retired, discarded = replace_configurable_providers(providers, settings)
            bind_suwayomi_hooks()
            retired_providers.extend(retired)
            for item in discarded:
                await item.aclose()
            retire_stale_suwayomi_identities()

    @app.get("/api/system/suwayomi")
    async def suwayomi_status():
        return _suwayomi_runtime_status()

    @app.post("/api/system/suwayomi/install")
    async def suwayomi_install():
        # Installing is how an external/legacy setup migrates: no mode switch
        # is required first, the successful install adopts managed mode.
        try:
            await suwayomi_runtime.install()
        except SuwayomiRuntimeBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SuwayomiRuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        ready = await suwayomi_runtime.wait_ready()
        defaults: list[str] = []
        if ready:
            await _adopt_managed_suwayomi()
            defaults = await install_language_catalogue()
        return {
            **_suwayomi_runtime_status(),
            "ready": ready,
            "default_extensions": defaults,
        }

    @app.post("/api/system/suwayomi/restart")
    async def suwayomi_restart():
        _require_managed_suwayomi()
        if not suwayomi_runtime.installed():
            raise HTTPException(status_code=409, detail="Suwayomi is not installed")
        try:
            await suwayomi_runtime.restart()
        except SuwayomiRuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        ready = await suwayomi_runtime.wait_ready()
        return {**_suwayomi_runtime_status(), "ready": ready}

    @app.post("/api/system/suwayomi/stop")
    async def suwayomi_stop():
        _require_managed_suwayomi()
        await suwayomi_runtime.stop(operator=True)
        return _suwayomi_runtime_status()

    @app.get("/api/system/suwayomi/extensions")
    async def suwayomi_extensions(
        language: str | None = Query(default=None, max_length=16),
        refresh: bool = Query(default=False),
    ):
        _require_managed_suwayomi()
        if language == "*":
            languages: tuple[str, ...] | None = None
        elif language:
            languages = (language,)
        else:
            languages = settings.search_language_codes
        try:
            async with _managed_suwayomi_session():
                extensions = await suwayomi_runtime.list_extensions(
                    languages=languages, refresh=refresh
                )
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - surface the engine's error
            raise HTTPException(status_code=502, detail=str(exc)[:300]) from exc
        return {"extensions": extensions, "count": len(extensions)}

    @app.get("/api/system/suwayomi/languages")
    async def suwayomi_languages():
        _require_managed_suwayomi()
        try:
            async with _managed_suwayomi_session():
                languages = await suwayomi_runtime.list_languages()
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=str(exc)[:300]) from exc
        return {"languages": languages}

    @app.post("/api/system/suwayomi/update")
    async def suwayomi_update_now():
        """Force what the daily maintenance does: server JAR + extensions."""

        _require_managed_suwayomi()
        result = await maintain_managed_suwayomi(force=True)
        return {**_suwayomi_runtime_status(), "maintenance": result}

    @app.get("/api/system/suwayomi/extensions/{pkg_name}/icon")
    async def suwayomi_extension_icon(pkg_name: str):
        try:
            async with _managed_suwayomi_session():
                items = await suwayomi_runtime.list_extensions()
                icon_path = next(
                    (
                        str(item.get("icon_path") or "")
                        for item in items
                        if item.get("pkg_name") == pkg_name
                    ),
                    "",
                )
                if not icon_path:
                    raise HTTPException(
                        status_code=404, detail="No icon for this extension"
                    )
                content, media_type = await suwayomi_runtime.fetch_icon(icon_path)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - a missing icon is not a fault
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        # Only raster images are served from Tankarr's origin: an extension
        # store cannot make the browser render HTML or SVG script here.
        if not media_type.startswith("image/") or "svg" in media_type:
            media_type = "application/octet-stream"
        return Response(
            content=content,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @app.post("/api/system/suwayomi/extensions")
    async def suwayomi_set_extension(payload: dict[str, object]):
        _require_managed_suwayomi()
        pkg_name = str(payload.get("pkg_name") or "").strip()
        if not pkg_name.startswith("eu.kanade.tachiyomi.extension."):
            raise HTTPException(status_code=400, detail="Unknown extension package")
        try:
            async with _managed_suwayomi_session():
                result = await suwayomi_runtime.set_extension(
                    pkg_name, installed=bool(payload.get("installed", True))
                )
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - surface the engine's error
            raise HTTPException(status_code=502, detail=str(exc)[:300]) from exc
        return result

    @app.post("/api/system/suwayomi/test")
    async def suwayomi_test_sources(payload: dict[str, object] | None = None):
        """Probe every enabled source, streaming verdicts as they land.

        NDJSON: a ``start`` line with the total, one ``result`` line per
        source the moment its probe finishes, and a closing ``done`` line.
        Every verdict also feeds the perennial standings, so running a test
        after adding providers draws up their first ranking.
        """

        _require_managed_suwayomi()
        language = str((payload or {}).get("language") or settings.default_language)
        try:
            async with _managed_suwayomi_session():
                sources = await suwayomi_runtime.list_sources()
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=str(exc)[:300]) from exc
        selected_ids = {str(item) for item in settings.suwayomi_source_id_set}
        candidates = [
            source
            for source in sources
            if source["language"] in {language.casefold(), "all", "multi"}
            and (not selected_ids or source["id"] in selected_ids)
        ]

        async def stream():
            async with suwayomi_runtime.retain():
                yield (
                    json.dumps(
                        {
                            "type": "start",
                            "language": language,
                            "count": len(candidates),
                        }
                    )
                    + "\n"
                )
                async for item in suwayomi_runtime.test_sources_iter(
                    candidates,
                    language=language,
                    timeout=float(settings.suwayomi_search_timeout_seconds),
                ):
                    database.record_source_health(
                        f"suwayomi:{item['id']}",
                        ok=item["verdict"] != "unreachable",
                        reason=str(item.get("error") or ""),
                    )
                    yield json.dumps({"type": "result", **item}) + "\n"
                yield json.dumps({"type": "done"}) + "\n"

        return StreamingResponse(stream(), media_type="application/x-ndjson")

    @app.post("/api/settings/test/provider/{provider_name}")
    async def test_download_provider(
        provider_name: str, changes: dict[str, object] | None = None
    ):
        allowed_by_provider = {
            "suwayomi": {
                "search_languages",
                "suwayomi_enabled",
                "suwayomi_url",
                "suwayomi_username",
                "suwayomi_password",
                "suwayomi_language",
                "suwayomi_source_ids",
                "suwayomi_mode",
                "suwayomi_managed_heap_mb",
                "suwayomi_public_url",
                # Not used by the probe, but Settings pages opened before an
                # upgrade still send it with the rest of the Suwayomi form.
                "suwayomi_extension_store",
            },
        }
        allowed = allowed_by_provider.get(provider_name)
        if allowed is None:
            raise HTTPException(status_code=404, detail="Unknown download provider")
        try:
            candidate = preview_settings(
                settings,
                changes or {},
                allowed=allowed,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        probe_registry = build_providers(candidate)
        selected = probe_registry.get(provider_name)
        if selected is None:
            for item in probe_registry.values():
                await item.aclose()
            return {
                "ok": False,
                "provider": provider_name,
                "error": f"{provider_name} is disabled",
            }
        timeout = 30.0
        try:
            details = await asyncio.wait_for(selected.healthcheck(), timeout=timeout)
            result = {
                "ok": True,
                "provider": selected.name,
                "label": selected.label,
            }
            if isinstance(details, dict):
                if provider_name == "suwayomi":
                    source_details = await selected.source_catalog(
                        candidate.search_language_codes
                    )
                    details["source_details"] = source_details
                    details["sources"] = sum(
                        1 for item in source_details if item["enabled"]
                    )
                for key in (
                    "language",
                    "sources",
                    "source_details",
                ):
                    if key in details:
                        result[key] = details[key]
            return result
        except Exception as exc:  # noqa: BLE001 - connection failure is the result
            return {
                "ok": False,
                "provider": provider_name,
                "error": failure_text(exc)[:300],
            }
        finally:
            for item in probe_registry.values():
                await item.aclose()

    @app.post("/api/settings/test/prowlarr")
    async def test_prowlarr(changes: dict[str, object] | None = None):
        try:
            candidate = preview_settings(
                settings,
                changes or {},
                allowed={
                    "prowlarr_enabled",
                    "prowlarr_url",
                    "prowlarr_api_key",
                    "prowlarr_indexer_ids",
                    "prowlarr_categories",
                },
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        probe_client = ProwlarrClient(candidate)
        try:
            return await probe_client.probe()
        except Exception as exc:  # noqa: BLE001 - connection failure is the result
            return {"ok": False, "error": redact_secrets(str(exc))[:300]}

    @app.post("/api/settings/test/internet-archive")
    async def test_internet_archive(changes: dict[str, object] | None = None):
        try:
            candidate = preview_settings(
                settings, changes or {}, allowed={"internet_archive_enabled"}
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        probe_client = InternetArchiveClient(candidate)
        try:
            return await probe_client.probe()
        finally:
            await probe_client.aclose()

    @app.post("/api/settings/test/komga")
    async def test_komga_shortcut(changes: dict[str, object] | None = None):
        try:
            candidate = preview_settings(
                settings,
                changes or {},
                allowed={
                    "komga_link_enabled",
                    "komga_url",
                    "komga_library_id",
                    "komga_auth_method",
                    "komga_api_key",
                    "komga_username",
                    "komga_password",
                },
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not candidate.komga_link_enabled:
            return {"ok": False, "error": "Komga shortcut is disabled"}
        probe_client = KomgaClient(candidate)
        try:
            return await probe_client.probe_catalogue()
        except Exception as exc:  # noqa: BLE001 - connection failure is the result
            return {"ok": False, "error": redact_secrets(str(exc))[:300]}

    @app.post("/api/settings/test/qbittorrent")
    async def test_qbittorrent(changes: dict[str, object] | None = None):
        try:
            candidate = preview_settings(
                settings,
                changes or {},
                allowed={
                    "qbittorrent_url",
                    "qbittorrent_username",
                    "qbittorrent_password",
                    "qbittorrent_category",
                    "sabnzbd_url",
                    "sabnzbd_api_key",
                    "sabnzbd_category",
                    "sabnzbd_complete_path",
                },
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        probe_client = QBitTorrentClient(candidate)
        if not probe_client.configured:
            return {"ok": False, "error": "qBittorrent is not configured"}
        try:
            return await probe_client.probe()
        except Exception as exc:  # noqa: BLE001 - the failure is the result
            return {"ok": False, "error": redact_secrets(str(exc))[:300]}
        finally:
            await probe_client.aclose()

    @app.post("/api/settings/test/sabnzbd")
    async def test_sabnzbd(changes: dict[str, object] | None = None):
        try:
            candidate = preview_settings(
                settings,
                changes or {},
                allowed={
                    "sabnzbd_url",
                    "sabnzbd_api_key",
                    "sabnzbd_category",
                    "sabnzbd_complete_path",
                },
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        probe_client = SABnzbdClient(candidate)
        if not probe_client.configured:
            return {"ok": False, "error": "SABnzbd is not configured"}
        try:
            result = await probe_client.probe()
            await probe_client.ensure_category()
            return result
        except Exception as exc:  # noqa: BLE001 - the failure is the result
            return {"ok": False, "error": redact_secrets(str(exc))[:300]}
        finally:
            await probe_client.aclose()

    @app.post("/api/settings/test/ntfy")
    async def test_ntfy(changes: dict[str, object] | None = None):
        try:
            candidate = preview_settings(
                settings,
                changes or {},
                allowed={"ntfy_url", "ntfy_topic"},
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await Notifier(candidate).test_delivery()

    @app.post("/api/settings/test/notifications/{channel}")
    async def test_notification_channel(
        channel: str, changes: dict[str, object] | None = None
    ):
        allowed = CHANNEL_SETTINGS.get(channel)
        if allowed is None:
            raise HTTPException(status_code=404, detail="Unknown notification channel")
        try:
            candidate = preview_settings(settings, changes or {}, allowed=set(allowed))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await Notifier(candidate).test_delivery(channel)

    @app.post("/api/settings/test/metadata/{source_name}")
    async def test_metadata_source(
        source_name: str, changes: dict[str, object] | None = None
    ):
        credential_by_source = dict(SPINE_SOURCE_FLAGS)
        credential = credential_by_source.get(source_name)
        if credential is None:
            raise HTTPException(status_code=404, detail="Unknown metadata source")
        try:
            candidate = preview_settings(
                settings,
                changes or {},
                allowed={credential},
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sources = build_metadata_sources(candidate)
        selected = next(item for item in sources if item.name == source_name)
        if not selected.configured:
            for source in sources:
                await source.aclose()
            return {"ok": False, "error": selected.unavailable_reason}
        try:
            query = "one piece" if source_name in SPINE_SOURCE_FLAGS else "one"
            results = await selected.search_series(query, limit=1)
            if source_name in SPINE_SOURCE_FLAGS and not results:
                return {
                    "ok": False,
                    "error": f"{selected.label} answered but returned no results",
                }
            return {"ok": True, "source": selected.label, "results": len(results)}
        except httpx.HTTPStatusError as exc:
            # The status alone tells the operator whether the key is wrong
            # (401/403), the daily quota is spent (429) or the service is down.
            return {
                "ok": False,
                "error": (
                    f"{selected.label} answered HTTP {exc.response.status_code}"
                    f"{_metadata_api_message(exc)}"
                ),
            }
        except Exception as exc:  # noqa: BLE001 - the failure is the result
            return {
                "ok": False,
                "error": f"{type(exc).__name__}: metadata API request failed",
            }
        finally:
            for source in sources:
                await source.aclose()

    @app.patch("/api/manga/{manga_id}/chapters/{chapter_id}/monitored")
    async def set_chapter_monitored(
        manga_id: str, chapter_id: str, request: MonitorChapterRequest
    ):
        try:
            chapter = database.get_chapter(chapter_id)
            if chapter["manga_id"] != manga_id:
                raise KeyError(chapter_id)
            updated = database.set_chapter_monitored(chapter_id, request.monitored)
            return {"chapter_id": chapter_id, "releases_updated": updated}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Chapter not found") from exc

    @app.patch("/api/manga/{manga_id}/volumes/{volume}/monitoring")
    async def set_volume_monitoring(
        manga_id: str, volume: str, request: MonitorVolumeRequest
    ):
        try:
            service.assert_mutations_allowed(db_only=True)
            return database.set_volume_monitor_override(manga_id, volume, request.state)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Series not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/import/scan")
    async def import_scan():
        try:
            return await run_api_blocking(importer.scan)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/import/uploads", status_code=201)
    async def create_import_upload():
        return await run_api_blocking(importer.create_upload)

    @app.put("/api/import/uploads/{upload_id}/files", status_code=201)
    async def upload_import_file(
        upload_id: str,
        request: Request,
        path: str = Query(min_length=1, max_length=1000),
    ):
        content_length: int | None = None
        if raw_length := request.headers.get("content-length"):
            try:
                content_length = int(raw_length)
            except ValueError:
                content_length = None
        try:
            return await importer.store_upload_file(
                upload_id,
                path,
                request.stream(),
                content_length=content_length,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            message = str(exc)
            if "safety limit" in message:
                status = 413
            elif "free space" in message:
                status = 507
            else:
                status = 400
            raise HTTPException(status_code=status, detail=message) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=507, detail=f"Import upload could not be stored: {exc}"
            ) from exc

    @app.get("/api/import/uploads/{upload_id}/scan")
    async def scan_import_upload(upload_id: str):
        try:
            return await run_api_blocking(importer.scan_upload, upload_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/import/uploads/{upload_id}", status_code=204)
    async def delete_import_upload(upload_id: str):
        try:
            await run_api_blocking(importer.delete_upload, upload_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return Response(status_code=204)

    @app.post("/api/import", status_code=202)
    async def start_import(request: ImportRequest):
        try:
            service.assert_mutations_allowed()
            return importer.start(
                [group.model_dump() for group in request.groups], request.language
            )
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Target series not found"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/manga/{manga_id}/manual-import", status_code=201)
    async def manual_import_existing_series(
        manga_id: str, request: ManualImportRequest
    ):
        language = enabled_search_language(request.language)
        try:
            return await importer.import_existing_series_archive(
                manga_id,
                request.path,
                language,
                [part.model_dump() for part in request.parts],
                source_url=request.source_url,
                source_name=request.source_name,
                confirm_language=request.confirm_language,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Manga not found") from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (zipfile.BadZipFile, zlib.error) as exc:
            raise HTTPException(
                status_code=409, detail=f"The archive is damaged: {exc}"
            ) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/import/status")
    async def import_status():
        return importer.state

    @app.get("/api/readonly-libraries")
    async def list_readonly_libraries():
        return {"roots": await run_api_blocking(readonly_libraries.list_roots)}

    @app.post("/api/readonly-libraries", status_code=201)
    async def add_readonly_library(request: ReadOnlyLibraryRootRequest):
        try:
            return await run_api_blocking(
                readonly_libraries.add_root, request.path, request.label
            )
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ReadOnlyLibraryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/readonly-libraries/{root_id}")
    async def remove_readonly_library(root_id: str):
        """Forget the root and its adopted books; the files stay where they are."""

        try:
            return await run_api_blocking(readonly_libraries.remove_root, root_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Read-only library not found"
            ) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/readonly-libraries/{root_id}/scan")
    async def scan_readonly_library(root_id: str):
        try:
            return await asyncio.to_thread(readonly_libraries.scan, root_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Read-only library not found"
            ) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/readonly-libraries/{root_id}/catalogue-matches")
    async def match_readonly_library_groups(
        root_id: str, request: CatalogueMatchRequest
    ):
        """Propose catalogue works for scan groups; adopts and writes nothing."""

        try:
            await run_api_blocking(readonly_libraries.get_root, root_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Read-only library not found"
            ) from exc
        source = catalogue_source()
        owners = await run_api_blocking(database.catalogue_identity_owners)
        return await match_catalogue(
            [group.model_dump() for group in request.groups],
            lambda query, limit: source.search_series(query, limit=limit),
            owners,
        )

    async def adopt_catalogue_series(catalogue_id: str, language: str):
        """Add a catalogue work as the target of an adoption, unmonitored.

        The same steps as adding it from Add Series, without the first search:
        the identity is pinned and sources are mapped in the background.
        """

        try:
            record = await catalogue_record(catalogue_id)
        except HTTPException as exc:
            raise ReadOnlyLibraryError(str(exc.detail)) from exc
        try:
            return await adds.add(record, language, "none")
        except ValueError as exc:
            raise ReadOnlyLibraryError(str(exc)) from exc

    readonly_libraries.catalogue_series = adopt_catalogue_series

    def adoption_groups(requested) -> list[dict[str, Any]]:
        groups = []
        for group in requested:
            payload = group.model_dump()
            if group.new_series is not None:
                payload["new_series"]["language"] = enabled_search_language(
                    group.new_series.language
                )
            if group.catalogue is not None:
                payload["catalogue"]["language"] = enabled_search_language(
                    group.catalogue.language
                )
            groups.append(payload)
        return groups

    @app.post("/api/readonly-libraries/{root_id}/adopt")
    async def adopt_readonly_library(root_id: str, request: AdoptRequest):
        groups = adoption_groups(request.groups)
        try:
            return await readonly_libraries.adopt(
                root_id, groups, monitor=request.monitor
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Read-only library not found"
            ) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReadOnlyLibraryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/readonly-libraries/{root_id}/jobs")
    async def start_readonly_library_job(root_id: str, request: ReadOnlyJobRequest):
        """Scan or adopt in the background; a quick job answers at once."""

        groups = adoption_groups(request.groups) if request.kind == "adopt" else []
        try:
            job = await readonly_libraries.start_job(
                root_id, request.kind, groups=groups, monitor=request.monitor
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Read-only library not found"
            ) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (FileNotFoundError, ReadOnlyLibraryBusy) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReadOnlyLibraryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await readonly_libraries.wait_job(job["id"], request.wait_seconds)

    @app.get("/api/readonly-libraries/jobs/{job_id}")
    async def readonly_library_job(job_id: str):
        try:
            return readonly_libraries.job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc

    @app.delete("/api/readonly-libraries/jobs/{job_id}")
    async def cancel_readonly_library_job(job_id: str):
        try:
            return readonly_libraries.cancel_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc

    @app.get("/api/readonly-libraries/{root_id}/volumes")
    async def readonly_library_volumes(root_id: str):
        try:
            await run_api_blocking(readonly_libraries.get_root, root_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="Read-only library not found"
            ) from exc
        return {
            "volumes": await run_api_blocking(
                readonly_libraries.volumes, root_id=root_id
            )
        }

    @app.get("/api/manga/{manga_id}/adopted-volumes")
    async def manga_adopted_volumes(manga_id: str):
        return {
            "volumes": await run_api_blocking(
                readonly_libraries.volumes, manga_id=manga_id
            )
        }

    @app.post("/api/monitor/run")
    async def run_monitor():
        try:
            service.assert_mutations_allowed()
            return await monitor.run_cycle()
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/library/folders/cleanup")
    async def preview_library_folder_cleanup():
        try:
            return await asyncio.to_thread(service.library_folder_cleanup)
        except (LibraryUnavailable, OSError) as exc:
            raise HTTPException(status_code=503, detail="Library unavailable") from exc

    @app.post("/api/library/folders/cleanup")
    async def delete_empty_library_folders(request: EmptyLibraryFolderDeleteRequest):
        try:
            return await service.delete_empty_library_folders(request.folders)
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/library/orphans")
    async def list_library_orphans():
        return await asyncio.to_thread(service.library_orphans)

    @app.post("/api/library/orphans/recycle")
    async def recycle_library_orphans(request: LibraryOrphanRecycleRequest):
        try:
            return await service.recycle_library_orphans(
                {item.folder: item.snapshot for item in request.folders}
            )
        except OrphanReviewStale as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (LibraryUnavailable, RecoveryBlocked) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/library/naming/preview")
    async def preview_library_naming():
        try:
            return await service.rename_library()
        except LibraryUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/library/naming/apply")
    async def apply_library_naming(request: LibraryNamingApplyRequest):
        try:
            return await service.rename_library(snapshot=request.snapshot)
        except LibraryUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (LibraryRenameError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/library/organize")
    async def organize_library(dry_run: bool = Query(default=False)):
        result = await service.organize_library(dry_run=dry_run)
        if result["organization_blocked"]:
            raise HTTPException(status_code=409, detail=result)
        return result

    def operation_probes():
        checks = {name: item.healthcheck for name, item in providers.items()}
        if settings.prowlarr_enabled:
            checks["Prowlarr"] = prowlarr.probe
        if settings.internet_archive_enabled:
            checks["Internet Archive"] = internet_archive.probe
        if settings.qbittorrent_url:
            checks["qBittorrent"] = qbittorrent.probe
        if settings.sabnzbd_url:
            checks["SABnzbd"] = sabnzbd.probe
        if effective_reader_kind(settings) not in {"none", "url"}:
            checks["Reader"] = test_reader
        return checks

    register_operations_routes(
        app,
        settings=settings,
        database=database,
        service=service,
        add_manga=add_manga,
        reader_link=get_manga_reader_link,
        probes=operation_probes,
        maintenance=maintenance,
    )

    from tankarr.chapter_recovery import register_chapter_recovery_routes

    register_chapter_recovery_routes(app, service, worker)
    register_chapter_map_routes(app, database, service)
    register_verified_book_routes(app, database, service)
    register_library_root_routes(app, service, library_moves)
    books, native_reader = register_native_reader_routes(app, settings, database)
    register_opds_routes(app, settings, database, metadata, books)
    register_reader_app_routes(
        app,
        settings,
        database,
        native_reader,
        library_snapshot=reader_app_library,
        series_metadata=metadata.metadata_for,
        cover=series_metadata_artwork_thumbnail,
    )
    reader_text.queue = app.state.reader_workers
    app.state.reader_workers.local = reader_text
    register_reader_vision_routes(app, reader_vision)
    assembler = register_assemble_routes(app, database, service)
    assembly_batch = BookAssemblyBatch(
        assembler, busy=lambda: bool(importer.state.get("running"))
    )
    register_assembly_batch_routes(app, assembly_batch)
    monitor.book_assembly = assembly_batch
    app.state.book_assembly = assembly_batch
    app.state.series_audit = register_audit_routes(app, database, service)
    app.state.discovery = register_discovery_routes(
        app, settings, database, metadata.sources, mark=requests.mark
    )
    own_requests = register_request_routes(
        app, settings, requests, users, enabled_search_language
    )
    register_api_v1_routes(app, search=search, requests=own_requests)
    register_personal_notification_routes(app, settings, outbox)
    register_recommendation_routes(app, settings, recommendations)
    register_reading_list_routes(app, reading_lists)
    from tankarr.translation_routes import register_translation_routes

    register_translation_routes(app, translations, monitor)

    # ------------------------------------------------------------ tasks
    tasks = TaskRegistry()

    def _release_monitor_status() -> dict[str, Any]:
        status = monitor.status()
        return {
            "enabled": bool(status["enabled"]),
            "last_run_at": status["last_cycle_at"],
            "last_error": status["last_cycle_error"],
        }

    def _wanted_search_status() -> dict[str, Any]:
        status = monitor.status()["wanted_search"]
        return {
            "enabled": bool(status["enabled"]),
            "running": bool(status["running"]),
            "last_run_at": status["last_search_at"],
            "next_run_at": status["next_search_at"],
            "last_error": status["last_error"],
            "last_result": status["last_result"],
        }

    def _metadata_status() -> dict[str, Any]:
        status = cached_metadata_status()
        return {
            "enabled": bool(status["enabled"]),
            "running": bool(status["running"]),
            "last_run_at": status["last_cycle_at"],
            "last_error": status["last_cycle_error"],
        }

    def _download_clients_status() -> dict[str, Any]:
        status = torrents.status()
        return {
            "enabled": bool(status["configured"]),
            "last_run_at": status["last_poll_at"],
            "last_error": status["last_error"],
        }

    def _orphan_sweep_status() -> dict[str, Any]:
        sweep = torrents.last_orphan_sweep or {}
        return {
            "enabled": bool(qbittorrent.configured),
            "last_run_at": sweep.get("at"),
            "last_result": sweep or None,
        }

    def _maintenance_status() -> dict[str, Any]:
        jobs = maintenance.status()["jobs"]
        attempts = [
            job["last_attempt_at"]
            for job in jobs.values()
            if job.get("last_attempt_at")
        ]
        errors = [job["error"] for job in jobs.values() if job.get("error")]
        return {
            "enabled": not settings.restored_safe_mode,
            "running": any(job.get("status") == "running" for job in jobs.values()),
            "last_run_at": max(attempts) if attempts else None,
            "last_error": errors[0] if errors else None,
            "last_result": {name: job.get("status") for name, job in jobs.items()},
        }

    def _komga_status() -> dict[str, Any]:
        status = service.komga_refresh_status()
        last = status.get("last_result") or {}
        due_in = status.get("next_due_in_seconds")
        return {
            "enabled": bool(status["enabled"]),
            "last_run_at": last.get("attempted_at") or last.get("completed_at"),
            "next_run_at": (
                (datetime.now(UTC) + timedelta(seconds=float(due_in))).isoformat(
                    timespec="seconds"
                )
                if status["enabled"] and due_in is not None
                else None
            ),
            "last_error": last.get("error")
            if last and not last.get("ready", True)
            else None,
        }

    def _update_status() -> dict[str, Any]:
        status = updates.status()
        return {
            "enabled": bool(status["enabled"]),
            "last_run_at": status["checked_at"],
            "last_error": status["error"],
            "last_result": {
                "latest": status["latest"],
                "update_available": status["update_available"],
            },
        }

    def _suwayomi_status() -> dict[str, Any]:
        return {
            "enabled": bool(settings.suwayomi_managed and suwayomi_runtime.installed()),
            "last_run_at": suwayomi_runtime.last_update_check_at,
        }

    def _import_list_status() -> dict[str, Any]:
        status = import_list.status()
        return {
            "enabled": status["enabled"],
            "running": status["running"],
            "last_run_at": status["last_run_at"],
            "last_error": status["last_error"],
            "last_result": status["last_result"],
        }

    async def _import_list_now() -> dict[str, Any]:
        if not import_list.enabled:
            raise RuntimeError("No AniList user name is configured")
        service.assert_mutations_allowed()
        return await import_list.sync()

    async def _feed_sync_now() -> dict[str, Any]:
        if not feed_sync.enabled:
            raise RuntimeError("Feed sync is off, or Prowlarr is not configured")
        return await feed_sync.run_once()

    async def _metadata_refresh_now() -> dict[str, Any]:
        return metadata.start_bulk_refresh(force=True)

    async def _komga_refresh_now() -> dict[str, Any]:
        if not service.komga_refresh_status()["enabled"]:
            raise RuntimeError("Komga is not configured")
        return await service.refresh_komga_library(reason="manual")

    for task in (
        ScheduledTask(
            "release_monitor",
            "Release monitor",
            "Checks monitored series for new chapters and queues them.",
            status=_release_monitor_status,
            run=lambda: monitor.run_cycle(),
            interval_seconds=lambda: settings.monitor_interval_seconds,
        ),
        ScheduledTask(
            "wanted_search",
            "Wanted recovery",
            "Searches every channel for the releases still missing from the library.",
            status=_wanted_search_status,
            run=lambda: monitor.search_wanted(trigger="manual"),
            interval_seconds=lambda: settings.wanted_search_interval_seconds,
        ),
        ScheduledTask(
            "feed_sync",
            "Feed sync",
            "Reads the newest releases of the indexers and grabs the wanted ones.",
            status=feed_sync.status,
            run=_feed_sync_now,
            interval_seconds=lambda: settings.feed_sync_interval_seconds,
        ),
        ScheduledTask(
            "metadata_refresh",
            "Metadata refresh",
            "Asks the catalogues again about every series whose record has aged.",
            status=_metadata_status,
            run=_metadata_refresh_now,
            interval_seconds=lambda: settings.metadata_refresh_interval_hours * 3600,
        ),
        ScheduledTask(
            "import_lists",
            "Import lists",
            "Adds the works of the AniList list that are not in the library yet.",
            status=_import_list_status,
            run=_import_list_now,
            interval_seconds=lambda: settings.import_list_interval_hours * 3600,
        ),
        ScheduledTask(
            "download_clients",
            "Download clients",
            "Follows the downloads handed to qBittorrent, SABnzbd and archive.org and imports the finished ones.",
            status=_download_clients_status,
            run=lambda: torrents.poll_once(),
            interval_seconds=lambda: settings.torrent_poll_interval_seconds,
        ),
        ScheduledTask(
            "orphan_sweep",
            "Torrent orphan sweep",
            "Removes Tankarr's own torrents whose download was deleted; reports foreign ones.",
            status=_orphan_sweep_status,
            run=lambda: torrents.sweep_orphans(),
            interval_seconds=lambda: ORPHAN_SWEEP_INTERVAL_SECONDS,
        ),
        ScheduledTask(
            "nightly_maintenance",
            "Nightly maintenance",
            "Backup, then the recycle-bin purge and the library repair check while nothing is downloading.",
            status=_maintenance_status,
            run=lambda: maintenance.run_once(force=True),
            schedule="Every night between 03:00 and 06:00",
        ),
        ScheduledTask(
            "komga_refresh",
            "Komga refresh",
            "Scans the linked Komga library and reapplies Tankarr's metadata and covers.",
            status=_komga_status,
            run=_komga_refresh_now,
            interval_seconds=lambda: settings.komga_refresh_interval_minutes * 60,
        ),
        ScheduledTask(
            "update_check",
            "Update check",
            "Asks GitHub whether a newer Tankarr release exists.",
            status=_update_status,
            run=lambda: updates.check(),
            interval_seconds=lambda: 86400,
        ),
        ScheduledTask(
            "suwayomi_maintenance",
            "Managed Suwayomi maintenance",
            "Updates the managed Suwayomi server and its extensions when a release is out.",
            status=_suwayomi_status,
            run=lambda: maintain_managed_suwayomi(force=True),
            interval_seconds=lambda: 86400,
        ),
    ):
        tasks.register(task)

    @app.get("/api/system/tasks")
    async def list_system_tasks():
        return {"tasks": tasks.snapshot()}

    @app.post("/api/system/tasks/{task_id}/run")
    async def run_system_task(task_id: str):
        try:
            return await tasks.run(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown task") from exc
        except TaskBusy as exc:
            raise HTTPException(
                status_code=409, detail=f"{exc} is already running"
            ) from exc
        except TaskNotRunnable as exc:
            raise HTTPException(
                status_code=409, detail=f"{exc} cannot be started by hand"
            ) from exc

    def collect_metrics() -> str:
        with database.connect() as connection:
            counts = database_samples(connection)
        return render_metrics(
            counts=counts,
            tasks=tasks.snapshot(),
            volumes={"data": settings.data_dir, "library": settings.library_dir},
            started_at=started_at,
            update=updates.status(),
            now=datetime.now(UTC).timestamp(),
        )

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics():
        body = await run_api_blocking(collect_metrics)
        return Response(
            content=body,
            media_type=METRICS_CONTENT_TYPE,
            headers={"Cache-Control": "no-store"},
        )

    frontend_dist = settings.frontend_dir or (
        Path(__file__).resolve().parent.parent / "frontend" / "dist"
    )
    if frontend_dist.exists():
        assets = frontend_dist / "assets"
        if assets.exists():
            app.mount("/assets", VersionedStaticFiles(directory=assets), name="assets")

        spa_headers = {
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
        }

        @app.get("/{full_path:page}", include_in_schema=False)
        async def spa(full_path: str):
            requested = frontend_dist / full_path
            if (
                full_path
                and requested.is_file()
                and frontend_dist in requested.resolve().parents
            ):
                headers = spa_headers if requested.name == "index.html" else None
                return FileResponse(requested, headers=headers)
            return FileResponse(frontend_dist / "index.html", headers=spa_headers)

    start_status_snapshot()
    return app
