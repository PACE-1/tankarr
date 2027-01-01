from __future__ import annotations

import hashlib
import ipaddress
import json
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tankarr.download_sources import (
    DOWNLOAD_PROVIDER_PRIORITY_DEFAULT,
    normalize_provider_priority,
)
from tankarr.languages import (
    SUPPORTED_LANGUAGE_CODES,
    normalize_language_code,
    normalize_language_list,
    parse_language_list,
)
from tankarr.source_ranking import SourceRanking, normalize_source_list


def validate_extension_store_url(value: str | None) -> str:
    """An extension repository index: an https URL, or empty for none."""

    text = (value or "").strip()
    if not text:
        return ""
    parts = urlparse(text)
    if parts.scheme != "https" or not parts.netloc or "@" in parts.netloc:
        raise ValueError(
            "suwayomi_extension_store must be an https:// URL without credentials"
        )
    return text


def normalize_setup_completed_at(value: str) -> str:
    try:
        completed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "setup_completed_at must be an ISO timestamp with timezone"
        ) from exc
    if completed.utcoffset() is None:
        raise ValueError("setup_completed_at must include a timezone")
    return completed.astimezone(UTC).isoformat()


# The MediaListStatus values of AniList's GraphQL schema.
ANILIST_LIST_STATUSES = (
    "CURRENT",
    "PLANNING",
    "COMPLETED",
    "DROPPED",
    "PAUSED",
    "REPEATING",
)


def normalize_anilist_statuses(value: str) -> str:
    """A comma-separated list of AniList list statuses, upper case, no repeats."""

    statuses: list[str] = []
    for item in str(value or "").split(","):
        status = item.strip().upper()
        if not status:
            continue
        if status not in ANILIST_LIST_STATUSES:
            raise ValueError(
                f"Unknown AniList list status {item.strip()!r}; use "
                + ", ".join(ANILIST_LIST_STATUSES)
            )
        if status not in statuses:
            statuses.append(status)
    if not statuses:
        raise ValueError("Choose at least one AniList list status")
    return ",".join(statuses)


# MangaBaka's content ratings, mildest first.
CATALOGUE_RATINGS = ("safe", "suggestive", "erotica", "pornographic")


NOTIFICATION_EVENTS = (
    "chapter_imported",
    "download_failed",
    "decision_needed",
    "series_completed",
    "volume_released",
    "request_created",
)
SKIP_EVENTS_SETTINGS = tuple(
    f"{channel}_skip_events"
    for channel in ("ntfy", "webhook", "discord", "telegram", "apprise")
)


def normalize_notification_events(value: str) -> str:
    chosen = {item.strip().casefold() for item in value.split(",")} - {""}
    if unknown := chosen - set(NOTIFICATION_EVENTS):
        raise ValueError(f"Unknown notification events: {', '.join(sorted(unknown))}")
    return ",".join(event for event in NOTIFICATION_EVENTS if event in chosen)


def normalize_personal_ntfy_url(value: str) -> str:
    parts = urlparse(value.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("personal_ntfy_url must be an http or https address")
    if parts.username or parts.password or parts.query or parts.fragment:
        # Every requester is shown this address.
        raise ValueError("personal_ntfy_url must not hold a login or a query")
    return value.strip().rstrip("/")


def normalize_catalogue_rating(value: str) -> str:
    rating = str(value or "").strip().casefold()
    if rating not in CATALOGUE_RATINGS:
        raise ValueError(
            "The highest content rating must be one of " + ", ".join(CATALOGUE_RATINGS)
        )
    return rating


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        hide_input_in_errors=True,
        env_prefix="TANKARR_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "0.0.0.0"
    port: int = 8787
    # Sub-path behind a reverse proxy ("/tankarr"); empty serves the root.
    url_base: str = ""
    # debug, info, warning or error; the console and the log file share it.
    log_level: str = "info"
    data_dir: Path = Path("data")
    library_dir: Path = Path("data/library")
    # Series folder and file name templates; the defaults are naming v2.
    # Changing either renames nothing until the operator applies a preview.
    library_folder_template: str = "{Series} ({Authors})"
    library_file_template: str = "{Series} - {Volume} {Chapter} [{Language}]"
    import_dir: Path | None = None
    frontend_dir: Path | None = None
    default_language: str = "en"
    search_languages: str = "en"
    translation_enabled: bool = False
    translation_backend: Literal["auto", "mit", "hook"] = "auto"
    translation_hook_concurrency: int = Field(default=2, ge=1, le=16)
    translation_hook: str | None = None
    translation_hook_directory: Path | None = None
    translation_mit_worker: Path = (
        Path(__file__).resolve().parents[1] / "contrib/mit_worker.py"
    )
    mit_engine_root: Path | None = None
    mit_engine_revision: str | None = None
    mit_engine_python: Path | None = None
    mit_venv: Path | None = None
    mit_setup_python: str | None = None
    mit_config: Path | None = None
    mit_gpu: bool = False
    translation_vision_url: str | None = None
    translation_vision_model: str = ""
    translation_vision_api_key: str | None = Field(default=None, repr=False)
    # Legacy setting, ignored by automatic source selection.
    translation_source_languages: str = "auto"
    translation_processor_url: str | None = None
    translation_processor_token: str | None = Field(default=None, repr=False)
    translation_ai_url: str | None = None
    translation_ai_model: str = ""
    translation_ai_api_key: str | None = Field(default=None, repr=False)
    # Comma-separated host or container roots an earlier layout of this
    # installation recorded in the database (e.g. "/mnt/media/Comics"); files
    # found under them are resolved inside the current library directory.
    legacy_library_roots: str = ""
    provider_priority: str = ",".join(DOWNLOAD_PROVIDER_PRIORITY_DEFAULT)
    # Explicit source order per phase (comma-separated keys such as
    # "suwayomi:mangaplus,weebcentral"). Empty = class-based defaults;
    # backfill additionally inherits provider_priority.
    source_upgrade_enabled: bool = False
    # Treat chapters as placeholders: keep hunting the indexers for a book
    # whose chapters are all on disk. The duplicate cleanup retires the
    # chapters only after the book's pages prove it holds them.
    book_upgrade_enabled: bool = False
    release_preference_profile: Literal["balanced", "official", "curated"] = "balanced"
    # Measure imported chapters against the series' own page geometry and
    # replace the ones that carry a fraction of it, when another source has
    # the chapter. Never deletes without a replacement.
    page_quality_recovery_enabled: bool = True
    # Once a chapter's content is proven to sit inside a book Tankarr owns,
    # the chapter file is a duplicate: remove it on the monitor's cycle
    # instead of waiting for the operator to press the button. Files go
    # through the same quarantine as the manual deletion.
    duplicate_cleanup_enabled: bool = True
    # Automatic all-books retirement must prove the chapter pages first.
    # "on" retains the legacy map-only policy as an explicit operator choice.
    retire_redundant_chapters: Literal["off", "verified", "on"] = "verified"
    retire_recycle: bool = True
    # Unit preference when both chapters and books can complete a series.
    preferred_unit: Literal["chapters", "volumes"] = "volumes"
    # When volumes can finish a series and chapters cannot, follow volumes
    # and stop monitoring chapter releases that have no file. An explicit
    # unit on the series is left alone. Downloaded chapter files stay.
    auto_unit_strategy: bool = True
    assemble_books_automatically: bool = False
    # A policy, not a preference: no acquisition path (add-time search,
    # source refresh, Wanted, slot search, failover, retry, recovery) may
    # queue a chapter or fall back to another language. Missing volumes stay
    # Wanted until a whole volume is offered.
    enforce_complete_volumes: bool = False
    source_priority_fresh: str = ""
    source_priority_backfill: str = ""
    suwayomi_enabled: bool = False
    # "managed": Tankarr installs and supervises the official Suwayomi-Server
    # JAR inside its own container (loopback only, no authentication).
    # "external": connect to a Suwayomi server you run yourself.
    suwayomi_mode: str = "managed"
    suwayomi_managed_heap_mb: int = Field(default=256, ge=128, le=1024)
    suwayomi_managed_metaspace_mb: int = Field(default=384, ge=128, le=1024)
    # Managed mode installs the Suwayomi-Server release pinned in the source
    # (tankarr/suwayomi_runtime.py, PINNED_RELEASE). The daily maintenance
    # reports newer upstream releases; it installs them only when this is on.
    suwayomi_auto_update: bool = False
    # Install the extension of a work's free official platform on its own
    # (managed runtime only), so official sources map by themselves.
    suwayomi_auto_install_official: bool = True
    # Index URL of the Mihon/Tachiyomi-compatible extension repository the
    # managed server installs extensions from. Tankarr ships none: the
    # operator chooses a repository, as Mihon and Suwayomi themselves do.
    suwayomi_extension_store: str = ""
    # Browser-facing address for "Open Suwayomi"; empty = derived from the
    # Tankarr host and port 4567, where the managed runtime serves its web UI.
    suwayomi_public_url: str | None = None
    suwayomi_url: str = "http://suwayomi:4567"
    suwayomi_username: str | None = None
    suwayomi_password: str | None = Field(default=None, repr=False)
    suwayomi_language: str = "en"
    suwayomi_source_ids: str = ""
    # Sources the operator installs are enabled, NSFW or not; the per-source
    # search budget is an internal constant, not a knob.
    suwayomi_search_timeout_seconds: float = Field(default=30.0, ge=2.0, le=120.0)
    # Managed mode only. Suwayomi stores every search and chapter fetch, and
    # the pinned server cannot delete them. Tankarr removes rows it does not
    # track, in small batches, while the server is stopped.
    suwayomi_catalogue_cleanup_enabled: bool = True
    suwayomi_catalogue_cleanup_interval_hours: int = Field(default=6, ge=1, le=168)
    suwayomi_catalogue_max_age_hours: int = Field(default=24, ge=1, le=2160)
    # Compact the managed database during daily maintenance when it is large
    # and has grown since the last compaction. A stable file is left alone.
    suwayomi_catalogue_compact: bool = True
    # Minutes the managed server may sit with no Tankarr work before it is
    # stopped. 0 keeps it running for the life of the process. The next
    # download, search, chapter fetch or monitor pass starts it again.
    suwayomi_idle_shutdown_minutes: int = Field(default=10, ge=0, le=1440)
    prowlarr_enabled: bool = False
    prowlarr_url: str = "http://prowlarr:9696"
    prowlarr_api_key: str | None = Field(default=None, repr=False)
    prowlarr_indexer_ids: str = ""
    # archive.org as a direct-download book source (whole volumes only).
    internet_archive_enabled: bool = True
    prowlarr_categories: str = "7000,7020,7030"
    prowlarr_preferred_terms: str = Field(default="", max_length=2000)
    prowlarr_required_terms: str = Field(default="", max_length=2000)
    prowlarr_blocked_terms: str = Field(default="", max_length=2000)
    # Searches sent to the indexers in 24 hours before automatic ones wait;
    # 0 is no limit. For indexers that allow only so many a day.
    prowlarr_daily_searches: int = Field(default=0, ge=0, le=100_000)
    qbittorrent_url: str | None = None
    # The address a browser on the LAN can reach; qbittorrent_url is often a
    # Docker service name Tankarr resolves internally but a browser cannot.
    # Falls back to qbittorrent_url when unset.
    qbittorrent_public_url: str | None = None
    qbittorrent_username: str | None = None
    qbittorrent_password: str | None = Field(default=None, repr=False)
    qbittorrent_category: str = "tankarr"
    qbittorrent_save_path: str = "/data/downloads/tankarr"
    # Usenet client (SABnzbd): NZB releases found through Prowlarr. The
    # complete path is where SABnzbd itself writes; the download dir is the
    # same directory as Tankarr's container sees it.
    sabnzbd_url: str | None = None
    sabnzbd_public_url: str | None = None
    sabnzbd_api_key: str | None = Field(default=None, repr=False)
    sabnzbd_category: str = "tankarr"
    sabnzbd_complete_path: str = "/data/downloads/usenet"
    usenet_download_dir: Path | None = None
    torrent_download_dir: Path | None = None
    torrent_poll_interval_seconds: float = Field(default=10.0, ge=2.0, le=300.0)
    torrent_auto_import: bool = True
    # What happens to a torrent once its files are in the library:
    # seed (leave it to qBittorrent), remove_after_import, or
    # remove_when_seeded (qBittorrent pauses it at its ratio/time limits).
    torrent_completed_action: Literal[
        "seed", "remove_after_import", "remove_when_seeded"
    ] = "seed"
    # Torrents in Tankarr's category that no job references are removed
    # (with their files) once they are older than this.
    torrent_orphan_grace_hours: int = Field(default=24, ge=1, le=720)
    # A magnet whose metadata no peer delivers within this many minutes is
    # abandoned (removed from qBittorrent) so the next candidate release, a
    # usenet book for instance, gets its turn instead of the slot waiting on
    # a dead swarm forever.
    torrent_metadata_timeout_minutes: int = Field(default=30, ge=5, le=1440)
    # Give up a torrent that has made no progress for this long. 0 waits
    # forever, as qBittorrent does.
    torrent_stalled_timeout_minutes: int = Field(default=0, ge=0, le=43200)
    # Search for another release as soon as one fails, not at the next pass.
    failed_download_retry_enabled: bool = False
    # How long an automatic search lets a new release wait for a better one.
    usenet_delay_minutes: int = Field(default=0, ge=0, le=20160)
    torrent_delay_minutes: int = Field(default=0, ge=0, le=20160)
    # A v2 or repack replaces the file that the same group released before.
    release_revision_upgrades_enabled: bool = False
    request_timeout_seconds: float = 30.0
    download_concurrency: int = Field(default=12, ge=1, le=12)
    # Drain active chapters, retaining pending jobs across restarts. Local
    # imports and external translation processors continue independently.
    downloads_paused: bool = False
    # 0 delegates simultaneous chapter jobs entirely to the adaptive worker.
    # A positive value is an operator ceiling, never a forced concurrency.
    download_pipeline_max: int = Field(default=0, ge=0, le=64)
    import_max_expanded_bytes: int = Field(default=16 * 1024**3, ge=1024**2, le=1024**4)
    import_max_pages: int = Field(default=20000, ge=1, le=100000)
    import_subprocess_memory_mb: int = Field(default=1024, ge=128, le=16384)
    import_disk_reserve_bytes: int = Field(default=512 * 1024**2, ge=0, le=1024**4)
    backup_directory: Path | None = None
    backup_retention_count: int = Field(default=7, ge=1, le=365)
    automatic_library_cleanup_enabled: bool = False
    recycle_bin_retention_days: int = Field(default=7, ge=1, le=365)
    setup_completed_at: str | None = None
    # Restored control-plane data must be inspected before any background I/O.
    restored_safe_mode: bool = False
    monitor_enabled: bool = True
    # 30 minutes: long enough that a managed Suwayomi stopped after its idle
    # timeout is not started again a moment later by the next monitor pass.
    monitor_interval_seconds: float = Field(default=1800.0, ge=5.0, le=86400.0)
    # One cycle refreshes only series that are due, and stops after this
    # many seconds. The rest wait for later cycles, so a large library
    # cannot hold the managed Suwayomi server past the pause above.
    monitor_cycle_budget_seconds: float = Field(default=480.0, ge=30.0, le=3600.0)
    # A series that does not answer in time is recorded as a failure and
    # left until its backoff, instead of stalling the rest of the cycle.
    monitor_series_timeout_seconds: float = Field(default=90.0, ge=5.0, le=300.0)
    wanted_search_enabled: bool = True
    wanted_search_interval_seconds: float = Field(
        default=21600.0, ge=900.0, le=604800.0
    )
    # Series looked at per Wanted pass, most overdue first; the rest wait for
    # the next pass. Finished works back off between passes (search_cadence).
    wanted_search_budget: int = Field(default=25, ge=1, le=500)
    # Reads the indexers' newest releases and grabs the wanted ones. Off by
    # default: it is a new way to start downloads on its own.
    feed_sync_enabled: bool = False
    feed_sync_interval_seconds: float = Field(default=900.0, ge=900.0, le=21600.0)
    auth_method: str = "forms"
    auth_username: str | None = None
    auth_password: str | None = Field(default=None, repr=False)
    # Without a login, the first start creates one and prints it to the log.
    # false leaves an instance without credentials open: development only.
    auth_required: bool = True
    # false: requests from private and loopback addresses skip the login, the
    # "disabled for local addresses" of the other *arr applications.
    auth_required_for_local: bool = True
    # Reverse proxies whose forwarded client address is believed, as a
    # comma-separated list of addresses or networks; the "external"
    # authentication method accepts requests from them only.
    auth_trusted_proxies: str = ""
    oidc_enabled: bool = False
    oidc_issuer_url: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = Field(default="", repr=False)
    oidc_redirect_uri: str = ""
    oidc_scopes: str = "openid profile email"
    oidc_allowed_subjects: str = ""
    oidc_allowed_groups: str = ""
    # Either of these turns on one account per identity. Without both, every
    # allowed identity is the first administrator, as before accounts.
    oidc_admin_groups: str = ""
    oidc_owner_subjects: str = ""
    # Reject the username/password form. Startup fails unless OpenID Connect
    # is enabled and valid, so the option cannot lock the browser out.
    oidc_disable_local_login: bool = False
    # Ask GitHub once a day whether a newer release exists (System page).
    update_check_enabled: bool = True
    ntfy_url: str | None = None
    ntfy_topic: str = "tankarr"
    ntfy_on_chapter_imported: bool = True
    ntfy_on_download_failed: bool = True
    # A human has to decide: a new match review, or a slot every channel
    # has given up on.
    ntfy_on_decision_needed: bool = True
    # A series followed until its ending was marked completed.
    ntfy_on_series_completed: bool = True
    ntfy_on_volume_released: bool = True
    # Off: with one account there is nobody who requests anything.
    ntfy_on_request_created: bool = False
    # Events one channel leaves out, separated by commas.
    ntfy_skip_events: str = ""
    webhook_skip_events: str = ""
    discord_skip_events: str = ""
    telegram_skip_events: str = ""
    apprise_skip_events: str = ""
    # Users may name an ntfy topic or a Discord webhook of their own.
    personal_notifications: bool = False
    personal_ntfy_url: str = "https://ntfy.sh"
    # More notification channels; the ntfy_on_* switches gate them all.
    webhook_url: str | None = None
    webhook_token: str | None = Field(default=None, repr=False)
    discord_webhook_url: str | None = Field(default=None, repr=False)
    telegram_bot_token: str | None = Field(default=None, repr=False)
    telegram_chat_id: str | None = None
    apprise_url: str | None = None
    apprise_key: str | None = None
    apprise_urls: str | None = Field(default=None, repr=False)
    # Reader shortcut (independent of the optional Komga managed sync):
    # tankarr | auto | komga | kavita | stump | grimmory | url | none.
    # The built-in reader needs no second catalogue or synchronization job.
    reader_auto_index: bool = False
    reader_index_workers: bool = False
    reader_confirm_ocr: bool = False
    # Volumes the first scan cannot settle: read all their pages on this host.
    reader_page_ocr: bool = True
    # Second pass by a vision model on the local network. Pages go nowhere else.
    reader_vision_url: str | None = None
    reader_vision_model: str = "qwen3-vl:4b-instruct"
    reader_confirm_vision: bool = False
    reader_kind: str = "auto"
    # auto follows series metadata/page shape; manga is paged RTL and webtoon
    # is a continuous vertical strip.
    reader_display_mode: str = "auto"
    # Pages wider than this many pixels reach the built-in reader as smaller
    # WebP copies from a bounded cache. 0 always sends the original page.
    reader_page_max_width: int = Field(default=0, ge=0, le=8000)
    reader_url: str | None = None
    reader_api_key: str | None = Field(default=None, repr=False)
    reader_username: str | None = None
    reader_password: str | None = Field(default=None, repr=False)
    # API route from inside the Tankarr container (Docker service name);
    # containers usually cannot hairpin to the host's LAN-bound port.
    reader_internal_url: str | None = None
    # Where the reader mounts Tankarr's library (Stump: series are looked up
    # by folder path, which is deterministic; Grimmory: the libraries whose
    # folder covers this path are the ones Tankarr rescans).
    reader_library_path: str = "/data/comics"
    reader_series_url_template: str | None = None
    komga_link_enabled: bool = False
    komga_url: str | None = None
    # Optional infrastructure-only route for Docker/service discovery. It is
    # intentionally not exposed in Settings; users configure one browser URL.
    komga_internal_url: str | None = None
    komga_library_id: str | None = None
    komga_auth_method: str = "auto"
    komga_api_key: str | None = Field(default=None, repr=False)
    komga_username: str | None = None
    komga_password: str | None = Field(default=None, repr=False)
    komga_reconcile_timeout_seconds: float = Field(default=600.0, ge=1.0, le=3600.0)
    # Queue-drain scans keep normal imports immediate. This slower full scan is
    # a safety net for filesystem drift and changes made outside Tankarr.
    komga_refresh_interval_minutes: int = Field(default=360, ge=15, le=10080)
    metadata_enabled: bool = True
    # Opt-in: write ComicInfo AgeRating for works every rated catalogue marks
    # as adult. Turning it on retags the affected books on their next refresh.
    comicinfo_age_rating: bool = False
    # VIZ publishes no API: its chapter pages are read as a secondary check.
    viz_enabled: bool = True
    metadata_refresh_interval_hours: int = Field(default=168, ge=1, le=8760)
    author_refresh_interval_hours: int = Field(default=24, ge=1, le=720)
    mangabaka_api_url: str = "https://api.mangabaka.org/v1"
    mangaupdates_api_url: str = "https://api.mangaupdates.com/v1"
    anilist_api_url: str = "https://graphql.anilist.co"
    myanimelist_api_url: str = "https://api.myanimelist.net/v2"
    comicvine_api_key: str | None = Field(default=None, repr=False)
    metron_api_url: str = "https://metron.cloud/api"
    metron_username: str | None = None
    metron_password: str | None = Field(default=None, repr=False)
    # Import lists: opt-in, off while the AniList user name is empty. New
    # works from the list are added with the monitor mode below ("future":
    # new releases only, no backlog search).
    import_list_anilist_username: str = ""
    import_list_anilist_statuses: str = "CURRENT,PLANNING"
    import_list_monitor_mode: str = "future"
    import_list_interval_hours: int = Field(default=12, ge=1, le=168)
    # Reading progress to AniList: every user connects their own account. Off
    # until an administrator enters the client of an AniList application.
    anilist_client_id: str | None = None
    anilist_client_secret: str | None = Field(default=None, repr=False)
    # Discovery: trending, popular, upcoming and similar titles, read from
    # MangaBaka and AniList when somebody opens them. Opt-in.
    discovery_enabled: bool = False
    discovery_max_rating: str = "suggestive"

    @field_validator("url_base")
    @classmethod
    def validate_url_base(cls, value: object) -> str:
        from tankarr.url_base import normalize_url_base

        return normalize_url_base(value)

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: object) -> str:
        from tankarr.logs import normalize_log_level

        return normalize_log_level(value)

    @field_validator("setup_completed_at")
    @classmethod
    def validate_setup_completed_at(cls, value: str | None) -> str | None:
        return normalize_setup_completed_at(value) if value else None

    @field_validator(
        "mit_engine_root", "mit_engine_python", "mit_venv", "mit_config", mode="before"
    )
    @classmethod
    def blank_mit_path(cls, value):
        return value or None

    @field_validator("default_language", "suwayomi_language")
    @classmethod
    def validate_language(cls, value: str) -> str:
        return normalize_language_code(value)

    @field_validator("search_languages")
    @classmethod
    def validate_search_languages(cls, value: str) -> str:
        return normalize_language_list(value)

    @field_validator("provider_priority")
    @classmethod
    def validate_provider_priority(cls, value: str) -> str:
        return normalize_provider_priority(value)

    @field_validator("source_priority_fresh", "source_priority_backfill")
    @classmethod
    def validate_source_priority(cls, value: str) -> str:
        return normalize_source_list(value)

    @property
    def source_ranking(self) -> SourceRanking:
        return SourceRanking.from_settings(
            fresh=self.source_priority_fresh,
            backfill=self.source_priority_backfill,
            provider_priority=self.provider_priority_order,
            preference_profile=self.release_preference_profile,
        )

    @field_validator("import_list_anilist_username")
    @classmethod
    def validate_import_list_anilist_username(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("import_list_anilist_statuses")
    @classmethod
    def validate_import_list_anilist_statuses(cls, value: str) -> str:
        return normalize_anilist_statuses(value)

    @field_validator("import_list_monitor_mode")
    @classmethod
    def validate_import_list_monitor_mode(cls, value: str) -> str:
        from tankarr.monitoring import normalize_monitor_mode

        return normalize_monitor_mode(value)

    @field_validator(*SKIP_EVENTS_SETTINGS)
    @classmethod
    def validate_skip_events(cls, value: str) -> str:
        return normalize_notification_events(value)

    @field_validator("personal_ntfy_url")
    @classmethod
    def validate_personal_ntfy_url(cls, value: str) -> str:
        return normalize_personal_ntfy_url(value)

    @field_validator("discovery_max_rating")
    @classmethod
    def validate_discovery_max_rating(cls, value: str) -> str:
        return normalize_catalogue_rating(value)

    @field_validator("suwayomi_mode")
    @classmethod
    def validate_suwayomi_mode(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if normalized not in {"managed", "external"}:
            raise ValueError("TANKARR_SUWAYOMI_MODE must be 'managed' or 'external'")
        return normalized

    @field_validator("suwayomi_extension_store")
    @classmethod
    def validate_suwayomi_extension_store(cls, value: str) -> str:
        return validate_extension_store_url(value)

    @field_validator("suwayomi_public_url")
    @classmethod
    def validate_suwayomi_public_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return cls.validate_suwayomi_url(value)

    @field_validator("suwayomi_url")
    @classmethod
    def validate_suwayomi_url(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "TANKARR_SUWAYOMI_URL must be an HTTP(S) service URL without "
                "credentials, query, or fragment"
            )
        return normalized

    @field_validator("prowlarr_url")
    @classmethod
    def validate_prowlarr_url(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "TANKARR_PROWLARR_URL must be an HTTP(S) service root without "
                "credentials, path, query, or fragment"
            )
        return normalized

    @field_validator("qbittorrent_url", "qbittorrent_public_url")
    @classmethod
    def validate_qbittorrent_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "TANKARR_QBITTORRENT_URL must be an HTTP(S) service root without "
                "credentials, path, query, or fragment"
            )
        return normalized

    @field_validator("reader_vision_url")
    @classmethod
    def validate_reader_vision_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        from tankarr.settings_store import _validate_internal_service_url

        normalized = value.strip().rstrip("/")
        _validate_internal_service_url("TANKARR_READER_VISION_URL", normalized)
        return normalized

    @field_validator("reader_vision_model")
    @classmethod
    def validate_reader_vision_model(cls, value: str) -> str:
        from tankarr.reader_vision import validate_model

        return validate_model(value)

    @field_validator("sabnzbd_public_url")
    @classmethod
    def validate_sabnzbd_public_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "TANKARR_SABNZBD_PUBLIC_URL must be an HTTP(S) service root without "
                "credentials, path, query, or fragment"
            )
        return normalized

    @field_validator("library_folder_template")
    @classmethod
    def validate_library_folder_template(cls, value: str) -> str:
        from tankarr.naming import validate_template

        return validate_template(value, kind="folder")

    @field_validator("library_file_template")
    @classmethod
    def validate_library_file_template(cls, value: str) -> str:
        from tankarr.naming import validate_template

        return validate_template(value, kind="file")

    @field_validator("reader_kind")
    @classmethod
    def validate_reader_kind(cls, value: str) -> str:
        normalized = value.strip().casefold() or "auto"
        if normalized not in {
            "tankarr",
            "auto",
            "komga",
            "kavita",
            "stump",
            "grimmory",
            "url",
            "none",
        }:
            raise ValueError(
                "TANKARR_READER_KIND must be tankarr, auto, komga, kavita, stump, "
                "grimmory, url or none"
            )
        return normalized

    @field_validator("reader_page_max_width")
    @classmethod
    def validate_reader_page_max_width(cls, value: int) -> int:
        if 0 < value < 320:
            raise ValueError("reader_page_max_width must be 0 or at least 320")
        return value

    @field_validator("reader_display_mode")
    @classmethod
    def validate_reader_display_mode(cls, value: str) -> str:
        normalized = value.strip().casefold() or "auto"
        if normalized not in {"auto", "manga", "webtoon"}:
            raise ValueError(
                "TANKARR_READER_DISPLAY_MODE must be auto, manga or webtoon"
            )
        return normalized

    @property
    def reader_api_url(self) -> str | None:
        return self.reader_internal_url or self.reader_url

    @field_validator("reader_url", "reader_internal_url")
    @classmethod
    def validate_reader_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("TANKARR_READER_URL must be an http(s) URL")
        return normalized

    @field_validator("reader_series_url_template")
    @classmethod
    def validate_reader_template(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip()
        if not normalized.startswith(("http://", "https://")):
            raise ValueError(
                "The reader series URL template must start with http(s)://"
            )
        return normalized

    @field_validator("komga_url", "komga_internal_url")
    @classmethod
    def validate_komga_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "Komga URLs must be HTTP(S) service roots without credentials, "
                "path, query, or fragment"
            )
        return normalized

    @field_validator("komga_library_id")
    @classmethod
    def validate_komga_library_id(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip()
        if len(normalized) > 100 or any(
            character.isspace() for character in normalized
        ):
            raise ValueError("TANKARR_KOMGA_LIBRARY_ID is invalid")
        return normalized

    @field_validator("komga_auth_method")
    @classmethod
    def validate_komga_auth_method(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if normalized not in {"auto", "api_key", "basic"}:
            raise ValueError("TANKARR_KOMGA_AUTH_METHOD must be 'api_key' or 'basic'")
        return normalized

    @field_validator("qbittorrent_category")
    @classmethod
    def validate_qbittorrent_category(cls, value: str) -> str:
        normalized = value.strip()
        if (
            not normalized
            or len(normalized) > 50
            or not all(
                character.isalnum() or character in "._-" for character in normalized
            )
        ):
            raise ValueError(
                "TANKARR_QBITTORRENT_CATEGORY must contain only letters, numbers, "
                "dot, underscore, or dash"
            )
        return normalized

    @field_validator("qbittorrent_save_path")
    @classmethod
    def validate_qbittorrent_save_path(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        path = Path(normalized)
        if not normalized or not path.is_absolute() or ".." in path.parts:
            raise ValueError("TANKARR_QBITTORRENT_SAVE_PATH must be an absolute path")
        if normalized == "/":
            raise ValueError(
                "TANKARR_QBITTORRENT_SAVE_PATH cannot be the filesystem root"
            )
        return normalized

    @model_validator(mode="after")
    def validate_openid_connect(self) -> Settings:
        if self.oidc_enabled or self.oidc_disable_local_login:
            from tankarr.oidc import validate_oidc_settings

            validate_oidc_settings(self)
        return self

    @model_validator(mode="after")
    def validate_auth_credentials(self) -> Settings:
        if self.default_language not in self.search_language_codes:
            raise ValueError(
                "TANKARR_DEFAULT_LANGUAGE must also be enabled in "
                "TANKARR_SEARCH_LANGUAGES"
            )
        username_set = bool(self.auth_username)
        password_set = bool(self.auth_password)
        if username_set != password_set:
            raise ValueError(
                "TANKARR_AUTH_USERNAME and TANKARR_AUTH_PASSWORD must be set together"
            )
        if self.auth_username and ":" in self.auth_username:
            raise ValueError("TANKARR_AUTH_USERNAME cannot contain ':'")
        for name, value in (
            ("TANKARR_AUTH_USERNAME", self.auth_username),
            ("TANKARR_AUTH_PASSWORD", self.auth_password),
            ("TANKARR_SUWAYOMI_USERNAME", self.suwayomi_username),
            ("TANKARR_SUWAYOMI_PASSWORD", self.suwayomi_password),
            ("TANKARR_PROWLARR_API_KEY", self.prowlarr_api_key),
            ("TANKARR_QBITTORRENT_USERNAME", self.qbittorrent_username),
            ("TANKARR_QBITTORRENT_PASSWORD", self.qbittorrent_password),
            ("TANKARR_KOMGA_API_KEY", self.komga_api_key),
            ("TANKARR_KOMGA_USERNAME", self.komga_username),
            ("TANKARR_KOMGA_PASSWORD", self.komga_password),
        ):
            if value and ("\r" in value or "\n" in value):
                raise ValueError(f"{name} cannot contain line breaks")
        suwayomi_username_set = bool(self.suwayomi_username)
        suwayomi_password_set = bool(self.suwayomi_password)
        if suwayomi_username_set != suwayomi_password_set:
            raise ValueError(
                "TANKARR_SUWAYOMI_USERNAME and TANKARR_SUWAYOMI_PASSWORD must "
                "be set together"
            )
        qbittorrent_username_set = bool(self.qbittorrent_username)
        qbittorrent_password_set = bool(self.qbittorrent_password)
        if qbittorrent_username_set != qbittorrent_password_set:
            raise ValueError(
                "TANKARR_QBITTORRENT_USERNAME and TANKARR_QBITTORRENT_PASSWORD "
                "must be set together"
            )
        if self.qbittorrent_username and ":" in self.qbittorrent_username:
            raise ValueError("TANKARR_QBITTORRENT_USERNAME cannot contain ':'")
        komga_username_set = bool(self.komga_username)
        komga_password_set = bool(self.komga_password)
        if komga_username_set != komga_password_set:
            raise ValueError(
                "TANKARR_KOMGA_USERNAME and TANKARR_KOMGA_PASSWORD must be set together"
            )
        if self.komga_username and ":" in self.komga_username:
            raise ValueError("TANKARR_KOMGA_USERNAME cannot contain ':'")
        if self.komga_link_enabled and not self.komga_url:
            raise ValueError(
                "TANKARR_KOMGA_URL is required while the Komga shortcut is enabled"
            )
        if self.komga_link_enabled:
            if self.komga_effective_auth_method == "api_key" and not self.komga_api_key:
                raise ValueError(
                    "A Komga API key is required for the selected authentication method"
                )
            if self.komga_effective_auth_method == "basic" and not (
                self.komga_username and self.komga_password
            ):
                raise ValueError(
                    "A Komga username and password are required for the selected "
                    "authentication method"
                )
        invalid_source_ids = [
            item
            for item in self._csv(self.suwayomi_source_ids)
            if not item.isdecimal() or int(item) <= 0
        ]
        if invalid_source_ids:
            raise ValueError(
                "TANKARR_SUWAYOMI_SOURCE_IDS must contain positive numeric IDs"
            )
        for name, raw in (
            ("TANKARR_PROWLARR_INDEXER_IDS", self.prowlarr_indexer_ids),
            ("TANKARR_PROWLARR_CATEGORIES", self.prowlarr_categories),
        ):
            invalid_ids = [
                item
                for item in self._csv(raw)
                if not item.isdecimal() or int(item) <= 0
            ]
            if invalid_ids:
                raise ValueError(f"{name} must contain positive numeric IDs")
        return self

    @field_validator("auth_method")
    @classmethod
    def validate_auth_method(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if normalized not in {"forms", "basic", "external"}:
            raise ValueError(
                "TANKARR_AUTH_METHOD must be 'forms', 'basic' or 'external'"
            )
        return normalized

    @field_validator("auth_trusted_proxies")
    @classmethod
    def validate_auth_trusted_proxies(cls, value: object) -> str:
        return normalize_trusted_proxies(value)

    @model_validator(mode="after")
    def validate_external_authentication(self) -> Settings:
        if self.auth_method == "external" and not self.auth_trusted_proxies:
            raise ValueError(
                "TANKARR_AUTH_METHOD=external needs TANKARR_AUTH_TRUSTED_PROXIES, "
                "the addresses of the proxies that authenticate for Tankarr"
            )
        return self

    @property
    def auth_configured(self) -> bool:
        return bool(self.auth_username and self.auth_password)

    @property
    def trusted_proxy_networks(
        self,
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        return tuple(
            ipaddress.ip_network(item, strict=False)
            for item in self.auth_trusted_proxies.split(",")
            if item
        )

    @property
    def komga_effective_auth_method(self) -> str:
        """Resolve legacy configurations before an explicit UI choice is saved."""

        if self.komga_auth_method != "auto":
            return self.komga_auth_method
        if self.komga_api_key:
            return "api_key"
        if self.komga_username and self.komga_password:
            return "basic"
        return "api_key"

    @staticmethod
    def _csv(raw: str) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(item.strip() for item in raw.split(",") if item.strip())
        )

    @property
    def legacy_library_root_paths(self) -> tuple[Path, ...]:
        return tuple(Path(item) for item in self._csv(self.legacy_library_roots))

    @property
    def provider_priority_order(self) -> tuple[str, ...]:
        # The validator keeps the stored string canonical and total.
        return tuple(self.provider_priority.split(","))

    @property
    def suwayomi_managed(self) -> bool:
        return self.suwayomi_mode == "managed"

    @property
    def suwayomi_effective_url(self) -> str:
        """Where the Suwayomi GraphQL API actually lives for this mode."""

        if self.suwayomi_managed:
            return "http://127.0.0.1:4567"
        return self.suwayomi_url

    @property
    def suwayomi_effective_credentials(self) -> tuple[str | None, str | None]:
        if self.suwayomi_managed:
            # The managed server reuses Tankarr's own login so Settings can
            # link to its WebUI; without a Tankarr login it stays loopback-only.
            return self.suwayomi_managed_credentials or (None, None)
        return (self.suwayomi_username, self.suwayomi_password)

    @property
    def suwayomi_managed_credentials(self) -> tuple[str, str] | None:
        if self.auth_username and self.auth_password:
            return (self.auth_username, self.auth_password)
        return None

    @property
    def suwayomi_runtime_dir(self) -> Path:
        return self.data_dir / "suwayomi"

    @property
    def suwayomi_instance_token(self) -> str:
        """Token that namespaces every Suwayomi id Tankarr stores."""

        if self.suwayomi_managed:
            from tankarr.suwayomi_runtime import instance_token

            return instance_token(self.suwayomi_runtime_dir)
        return hashlib.sha1(self.suwayomi_url.encode()).hexdigest()[:8]

    @property
    def suwayomi_source_id_set(self) -> frozenset[int]:
        return frozenset(int(item) for item in self._csv(self.suwayomi_source_ids))

    @property
    def prowlarr_indexer_id_set(self) -> frozenset[int]:
        return frozenset(int(item) for item in self._csv(self.prowlarr_indexer_ids))

    @property
    def prowlarr_category_id_set(self) -> frozenset[int]:
        return frozenset(int(item) for item in self._csv(self.prowlarr_categories))

    @property
    def search_language_codes(self) -> tuple[str, ...]:
        return parse_language_list(self.search_languages)

    @property
    def search_language_set(self) -> frozenset[str]:
        return frozenset(self.search_language_codes)

    @property
    def translation_discovery_language_codes(self) -> tuple[str, ...]:
        """Languages searched for translation sources.

        With translation on, a series may only exist in another language, so
        source search, Wanted discovery, source candidates and external
        recovery walk every supported language, library languages first.
        Suwayomi extensions, reading languages and imports keep
        ``search_language_codes``: this widens where Tankarr looks, not what
        it installs or files in the library.
        """
        codes = self.search_language_codes
        if not self.translation_enabled:
            return codes
        return (*codes, *sorted(SUPPORTED_LANGUAGE_CODES - set(codes)))

    @property
    def database_path(self) -> Path:
        return self.data_dir / "tankarr.sqlite3"

    @property
    def staging_dir(self) -> Path:
        return self.data_dir / "staging"

    @property
    def metadata_secrets_path(self) -> Path:
        return self.data_dir / "metadata.env"

    @property
    def import_operation_path(self) -> Path:
        return self.data_dir / "import-operation.json"

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        if not self.restored_safe_mode:
            self.library_dir.mkdir(parents=True, exist_ok=True)


def normalize_trusted_proxies(value: object) -> str:
    """A canonical comma-separated list of addresses and networks."""

    networks: list[str] = []
    for item in str(value or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise ValueError(f"{item!r} is not an IP address or network") from None
        text = (
            str(network.network_address)
            if network.prefixlen == network.max_prefixlen
            else str(network)
        )
        if text not in networks:
            networks.append(text)
    return ",".join(networks)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    environment = Settings()
    restored = environment.data_dir / "restored-settings.json"
    if not restored.exists():
        return environment
    if restored.is_symlink():
        raise ValueError("Restored settings must not be a symlink")
    values = json.loads(restored.read_text(encoding="utf-8"))
    # Explicit environment/CLI .env values retain their usual precedence;
    # missing configuration is reconstructed from the verified backup.
    values.update(
        {name: getattr(environment, name) for name in environment.model_fields_set}
    )
    values["data_dir"] = environment.data_dir
    return Settings.model_validate(values)
