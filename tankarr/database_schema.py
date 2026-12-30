"""The main database's tables, and the steps that bring an older file up to date.

``DatabaseSchema.initialize`` runs at every start. The order of its steps
matters: tables, then columns, then repairs of the data, then triggers, and
the version last. Add a new step behind the existing ones and raise
``SCHEMA_VERSION``.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from typing import Any

from tankarr import __version__
from tankarr.access import OWNER_ID
from tankarr.anilist_progress import ANILIST_TABLES
from tankarr.catalogue_add import SERIES_SETUP_TABLE
from tankarr.database_common import ADOPTED_PROVIDER, utc_now
from tankarr.library_snapshot import install_revision_triggers
from tankarr.notification_outbox import OUTBOX_TABLES
from tankarr.quality_profile import QUALITY_PROFILE_TABLE
from tankarr.reading_lists import READING_LIST_TABLE
from tankarr.recommendations import DISMISSED_TABLE
from tankarr.request_rules import RULE_TABLE
from tankarr.requests import REQUEST_COLUMNS, REQUEST_TABLES
from tankarr.slot_history import SLOT_EVENT_TABLE, install_slot_history
from tankarr.status_snapshot import install_status_revision_triggers
from tankarr.torrent_sources import EXTERNAL_IMPORT_PROVIDERS
from tankarr.users import USER_TABLES

# One log name for the whole class, wherever a method lives.
logger = logging.getLogger("tankarr.database")


SCHEMA = """
CREATE TABLE IF NOT EXISTS manga (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    metadata_title TEXT,
    title_override TEXT,
    authors_override_json TEXT,
    manual_metadata_json TEXT,
    description TEXT NOT NULL DEFAULT '',
    cover_url TEXT,
    authors_json TEXT NOT NULL DEFAULT '[]',
    creator_links_json TEXT NOT NULL DEFAULT '[]',
    original_language TEXT,
    status TEXT,
    status_override TEXT,
    library_status_override TEXT,
    verified_chapter_count INTEGER,
    verified_chapter_source TEXT,
    verified_chapter_checked_at TEXT,
    expected_count_override INTEGER,
    expected_count_unit_override TEXT,
    year INTEGER,
    last_volume TEXT,
    last_chapter TEXT,
    available_languages_json TEXT NOT NULL DEFAULT '[]',
    external_correlations_json TEXT NOT NULL DEFAULT '[]',
    source_url TEXT,
    source_name TEXT,
    source_id TEXT,
    reader_mode_override TEXT,
    reader_direction_override TEXT,
    category_override TEXT,
    preferred_language TEXT NOT NULL DEFAULT 'en',
    monitor_mode TEXT NOT NULL DEFAULT 'none',
    future_monitoring_allowed INTEGER NOT NULL DEFAULT 1,
    future_monitoring_reason TEXT NOT NULL DEFAULT '',
    monitored INTEGER NOT NULL DEFAULT 1,
    auto_download INTEGER NOT NULL DEFAULT 0,
    assemble_books_automatically INTEGER NOT NULL DEFAULT 0,
    monitor_initialized INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    last_check_error TEXT,
    primary_source_error TEXT,
    primary_source_error_since TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chapter_release (
    id TEXT PRIMARY KEY,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    volume TEXT,
    chapter TEXT,
    source_chapter TEXT,
    edition_chapter TEXT,
    canonical_chapter TEXT,
    primary_chapter TEXT,
    numbering_status TEXT NOT NULL DEFAULT 'mapped',
    numbering_method TEXT NOT NULL DEFAULT 'legacy',
    numbering_confidence REAL NOT NULL DEFAULT 0.5,
    numbering_evidence_json TEXT NOT NULL DEFAULT '{}',
    numbering_version INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL,
    provider TEXT NOT NULL,
    groups_json TEXT NOT NULL DEFAULT '[]',
    publish_at TEXT,
    source_url TEXT NOT NULL,
    pages INTEGER,
    version INTEGER,
    downloaded INTEGER NOT NULL DEFAULT 0,
    library_path TEXT,
    library_sha256 TEXT,
    local_import_sha256 TEXT,
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chapter_manga_language
    ON chapter_release(manga_id, language, publish_at);

CREATE TABLE IF NOT EXISTS translation_discovery (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    cursor INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS translation_job (
    id TEXT PRIMARY KEY,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    slot_key TEXT NOT NULL,
    source_json TEXT NOT NULL,
    target_language TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    message TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    result_chapter_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(manga_id, slot_key, target_language)
);

CREATE TABLE IF NOT EXISTS manga_release_source (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    provider_manga_id TEXT NOT NULL,
    title TEXT NOT NULL,
    source_url TEXT,
    source_name TEXT,
    language TEXT NOT NULL,
    match_confidence REAL NOT NULL,
    match_reason TEXT NOT NULL,
    verified_by TEXT NOT NULL,
    source_role TEXT NOT NULL DEFAULT 'alternative',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_checked_at TEXT,
    last_error TEXT,
    error_since TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, provider, provider_manga_id)
);

CREATE INDEX IF NOT EXISTS idx_manga_release_source_manga
    ON manga_release_source(manga_id, enabled, provider);

CREATE TABLE IF NOT EXISTS series_chapter_map (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    volumes TEXT NOT NULL,
    chapters TEXT NOT NULL,
    exact INTEGER NOT NULL DEFAULT 1,
    release_date TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, source, volumes, chapters)
);

CREATE TABLE IF NOT EXISTS release_numbering_override (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    release_id TEXT PRIMARY KEY REFERENCES chapter_release(id) ON DELETE CASCADE,
    source_chapter TEXT NOT NULL,
    canonical_chapter TEXT NOT NULL,
    evidence TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- The inputs the last start-up numbering pass saw for each series, so the
-- next start reconciles only what changed since (see
-- _numbering_fingerprint_connection).
CREATE TABLE IF NOT EXISTS numbering_reconciliation (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS release_source_rejection (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    provider_manga_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, provider, provider_manga_id)
);

CREATE TABLE IF NOT EXISTS publication_pause (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    paused INTEGER NOT NULL DEFAULT 0,
    sources_json TEXT NOT NULL DEFAULT '[]',
    changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS release_block (
    chapter_id TEXT PRIMARY KEY REFERENCES chapter_release(id) ON DELETE CASCADE,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dismissed_alert (
    user_id INTEGER NOT NULL REFERENCES user_account(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    signature TEXT NOT NULL,
    dismissed_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);

CREATE TABLE IF NOT EXISTS source_failure (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source_key TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    transient_failures INTEGER NOT NULL DEFAULT 0,
    last_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, source_key)
);

CREATE TABLE IF NOT EXISTS wanted_attempt (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    slot_key TEXT NOT NULL,
    channel TEXT NOT NULL,
    outcome TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 1,
    first_attempted_at TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, slot_key, channel)
);

CREATE INDEX IF NOT EXISTS idx_wanted_attempt_manga
    ON wanted_attempt(manga_id, slot_key);

CREATE TABLE IF NOT EXISTS page_quality (
    chapter_id TEXT PRIMARY KEY REFERENCES chapter_release(id) ON DELETE CASCADE,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    verdict TEXT NOT NULL,
    normalized_height INTEGER NOT NULL DEFAULT 0,
    pages INTEGER NOT NULL DEFAULT 0,
    measured_pages INTEGER NOT NULL DEFAULT 0,
    median_aspect REAL NOT NULL DEFAULT 0,
    refusal_kind TEXT NOT NULL DEFAULT '',
    max_width INTEGER NOT NULL DEFAULT 0,
    median_width INTEGER NOT NULL DEFAULT 0,
    library_sha256 TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    measured_at TEXT NOT NULL
);

-- The language of a book's pages. Only reported, never a reason to refuse.
CREATE TABLE IF NOT EXISTS language_check (
    chapter_id TEXT PRIMARY KEY REFERENCES chapter_release(id) ON DELETE CASCADE,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    expected TEXT NOT NULL,
    detected TEXT,
    confidence REAL NOT NULL DEFAULT 0,
    verdict TEXT NOT NULL,
    source TEXT NOT NULL,
    sample_pages TEXT NOT NULL DEFAULT '[]',
    pages_read INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    library_sha256 TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_language_check_manga
    ON language_check(manga_id, verdict);

CREATE TABLE IF NOT EXISTS book_page_signatures (
    library_sha256 TEXT PRIMARY KEY,
    pages INTEGER NOT NULL DEFAULT 0,
    signatures TEXT NOT NULL DEFAULT '',
    computed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chapter_content_alignment (
    chapter_id TEXT PRIMARY KEY REFERENCES chapter_release(id) ON DELETE CASCADE,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    volume TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL,
    matched_pages INTEGER NOT NULL DEFAULT 0,
    pages INTEGER NOT NULL DEFAULT 0,
    min_distance INTEGER,
    chapter_sha256 TEXT NOT NULL DEFAULT '',
    book_sha256 TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chapter_content_alignment_manga
    ON chapter_content_alignment(manga_id);

CREATE INDEX IF NOT EXISTS idx_page_quality_manga
    ON page_quality(manga_id, verdict);

CREATE TABLE IF NOT EXISTS source_health (
    source_key TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    ema_success REAL NOT NULL DEFAULT 0.5,
    ema_speed_bps REAL NOT NULL DEFAULT 0,
    last_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_circuit (
    source_key TEXT PRIMARY KEY,
    failures INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0,
    failure_code TEXT NOT NULL DEFAULT ''
);

-- Releases that wait for a better one while the delay of their protocol runs.
CREATE TABLE IF NOT EXISTS pending_release (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    info_hash TEXT NOT NULL,
    volumes_json TEXT NOT NULL,
    chapter TEXT,
    release_json TEXT NOT NULL,
    dropped_at TEXT,
    UNIQUE(manga_id, info_hash)
);

-- What the indexers' feed listed, by a hash of each item's own id. A page
-- without one known row means that releases were missed in between.
CREATE TABLE IF NOT EXISTS seen_release (
    indexer_id INTEGER NOT NULL,
    release_key TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (indexer_id, release_key)
) WITHOUT ROWID;

-- Suwayomi numeric ids Tankarr looked at recently. Search stubs often keep
-- last_fetched_at at 0, so the age window cannot see them in Suwayomi's
-- own columns. Rows older than the window are deleted when the keep-set
-- is read.
CREATE TABLE IF NOT EXISTS suwayomi_catalogue_touch (
    manga_id INTEGER PRIMARY KEY,
    seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS download_job (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manga_id TEXT NOT NULL,
    chapter_id TEXT NOT NULL,
    requested_language TEXT NOT NULL,
    status TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'automatic',
    progress REAL NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    result_path TEXT,
    planned_path TEXT,
    language_evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS torrent_download (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    info_hash TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    language TEXT NOT NULL,
    category TEXT NOT NULL,
    indexer TEXT,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    seeders INTEGER NOT NULL DEFAULT 0,
    leechers INTEGER NOT NULL DEFAULT 0,
    trusted INTEGER NOT NULL DEFAULT 0,
    remake INTEGER NOT NULL DEFAULT 0,
    volume_hint TEXT,
    chapter_hint TEXT,
    publish_at TEXT,
    source_url TEXT NOT NULL,
    torrent_url TEXT NOT NULL,
    status TEXT NOT NULL,
    progress REAL NOT NULL DEFAULT 0,
    qbit_state TEXT,
    content_path TEXT,
    imported_paths_json TEXT NOT NULL DEFAULT '[]',
    language_evidence_json TEXT NOT NULL DEFAULT '{}',
    message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(manga_id, source, source_id)
);

-- Every torrent Tankarr ever handed to the client, kept after its job is
-- deleted: the orphan sweep removes only hashes recorded here.
CREATE TABLE IF NOT EXISTS torrent_ledger (
    info_hash TEXT PRIMARY KEY,
    added_at TEXT NOT NULL
);

-- Releases whose download failed for a reason that a retry of the same
-- release would not fix. Kept after the job is discarded, so automatic
-- searches never grab them again. Usenet rows also match the same post on
-- another indexer by normalized title and exact size.
CREATE TABLE IF NOT EXISTS release_blocklist (
    info_hash TEXT PRIMARY KEY,
    protocol TEXT NOT NULL,
    title TEXT NOT NULL,
    title_key TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    indexer TEXT,
    manga_id TEXT,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_release_blocklist_title
    ON release_blocklist(title_key, size_bytes);

CREATE INDEX IF NOT EXISTS idx_download_job_status_manga
    ON download_job(status, manga_id);

CREATE INDEX IF NOT EXISTS idx_torrent_download_manga
    ON torrent_download(manga_id, updated_at);

CREATE INDEX IF NOT EXISTS idx_torrent_download_status
    ON torrent_download(status, updated_at);

CREATE TABLE IF NOT EXISTS match_review (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    provider TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    title TEXT NOT NULL,
    source_name TEXT,
    source_url TEXT,
    confidence REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT,
    UNIQUE(manga_id, kind, candidate_id)
);

CREATE TABLE IF NOT EXISTS indexer_offer (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    volume TEXT NOT NULL,
    protocol TEXT NOT NULL,
    title TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, volume, protocol, title)
);

CREATE TABLE IF NOT EXISTS deletion_operation (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    disposition TEXT NOT NULL DEFAULT 'delete',
    replacement_chapter_id TEXT,
    replacement_sha256 TEXT,
    manifest_path TEXT NOT NULL,
    library_paths_json TEXT NOT NULL DEFAULT '[]',
    komga_attempts INTEGER NOT NULL DEFAULT 0,
    komga_last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS series_deletion_request (
    id TEXT PRIMARY KEY,
    manga_id TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_after REAL NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS setting (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reader_bookmark (
    user_id INTEGER NOT NULL REFERENCES user_account(id) ON DELETE CASCADE,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    chapter_id TEXT NOT NULL REFERENCES chapter_release(id) ON DELETE CASCADE,
    page_index INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, manga_id)
);

CREATE TABLE IF NOT EXISTS reader_preference (
    user_id INTEGER NOT NULL REFERENCES user_account(id) ON DELETE CASCADE,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    display_mode TEXT,
    reading_direction TEXT,
    PRIMARY KEY (user_id, manga_id)
);

CREATE TABLE IF NOT EXISTS metadata_source_record (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL,
    entity_key TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    match_confidence REAL NOT NULL,
    match_reason TEXT NOT NULL DEFAULT '',
    data_json TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, entity_type, entity_key, source)
);

CREATE TABLE IF NOT EXISTS metadata_manual_correlation (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, source)
);

CREATE TABLE IF NOT EXISTS metadata_provider_correlation (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    url TEXT NOT NULL,
    label TEXT NOT NULL,
    origin_provider TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, source)
);

CREATE TABLE IF NOT EXISTS series_metadata (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    data_json TEXT NOT NULL,
    artwork_path TEXT,
    artwork_sha256 TEXT,
    artwork_media_type TEXT,
    source_status_json TEXT NOT NULL DEFAULT '[]',
    last_enriched_at TEXT NOT NULL,
    last_synced_at TEXT,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS series_artwork_candidate (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_url TEXT NOT NULL,
    artwork_path TEXT NOT NULL,
    artwork_sha256 TEXT NOT NULL,
    artwork_media_type TEXT NOT NULL,
    source_width INTEGER NOT NULL,
    source_height INTEGER NOT NULL,
    score REAL NOT NULL,
    source_priority INTEGER NOT NULL,
    is_automatic INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, candidate_id)
);

CREATE TABLE IF NOT EXISTS series_artwork_preference (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS volume_metadata (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    volume_key TEXT NOT NULL,
    data_json TEXT NOT NULL,
    artwork_path TEXT,
    artwork_sha256 TEXT,
    artwork_media_type TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, volume_key)
);

CREATE TABLE IF NOT EXISTS volume_monitor_override (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    volume_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('monitored', 'ignored')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, volume_key)
);

CREATE TABLE IF NOT EXISTS wanted_search_state (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    last_search_at TEXT,
    next_search_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_found_at TEXT
);

CREATE TABLE IF NOT EXISTS metadata_sync_state (
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    payload_sha256 TEXT,
    artwork_sha256 TEXT,
    synced_at TEXT NOT NULL,
    last_error TEXT,
    PRIMARY KEY (target_kind, target_id)
);

CREATE TABLE IF NOT EXISTS author (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    -- Chosen by hand; while set it is the display name and refreshes keep it.
    display_name_override TEXT,
    merged_into TEXT REFERENCES author(id),
    last_refreshed_at TEXT,
    next_refresh_at TEXT,
    refresh_failures INTEGER NOT NULL DEFAULT 0,
    last_refresh_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS author_alias (
    author_id TEXT NOT NULL REFERENCES author(id) ON DELETE CASCADE,
    normalized_name TEXT NOT NULL,
    name TEXT NOT NULL,
    source_url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (author_id, normalized_name)
);

CREATE TABLE IF NOT EXISTS mangabaka_work (
    catalogue_id TEXT PRIMARY KEY,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS author_work (
    author_id TEXT NOT NULL REFERENCES author(id) ON DELETE CASCADE,
    catalogue_id TEXT NOT NULL REFERENCES mangabaka_work(catalogue_id) ON DELETE CASCADE,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (author_id, catalogue_id)
);

CREATE TABLE IF NOT EXISTS manga_author (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    author_id TEXT NOT NULL REFERENCES author(id),
    credited_names_json TEXT NOT NULL DEFAULT '[]',
    roles_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, author_id)
);

CREATE TABLE IF NOT EXISTS author_merge (
    source_author_id TEXT PRIMARY KEY REFERENCES author(id),
    target_author_id TEXT NOT NULL REFERENCES author(id),
    reason TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    merged_at TEXT NOT NULL
);

-- Additional library folders (library_roots.py). The main library is the
-- configured one and has no row; manga.library_root_id is NULL for its series.
CREATE TABLE IF NOT EXISTS library_root (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    identity TEXT NOT NULL,
    categories_json TEXT NOT NULL DEFAULT '[]',
    reader_library TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- Journal of series on their way to another folder (library_move.py).
CREATE TABLE IF NOT EXISTS library_move (
    id TEXT PRIMARY KEY,
    manga_id TEXT NOT NULL UNIQUE,
    source_root TEXT REFERENCES library_root(id),
    target_root TEXT REFERENCES library_root(id),
    state TEXT NOT NULL,
    files_json TEXT NOT NULL DEFAULT '[]',
    message TEXT NOT NULL DEFAULT '',
    retry_after REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- An existing collection Tankarr reads in place and never writes to.
CREATE TABLE IF NOT EXISTS readonly_library_root (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- Where an adopted book lives. Its chapter_release row (provider 'adopted')
-- has no library_path, so no managed-library code path can reach the file.
CREATE TABLE IF NOT EXISTS adopted_file (
    chapter_id TEXT PRIMARY KEY REFERENCES chapter_release(id) ON DELETE CASCADE,
    root_id TEXT NOT NULL REFERENCES readonly_library_root(id),
    relative_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    format TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    inode INTEGER,
    adopted_at TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    UNIQUE (root_id, relative_path)
);

-- Entries an import list (AniList) has already handled, per list account
-- (the AniList user name, case-folded): a new user name starts with an empty
-- history and does not inherit the previous account's outcomes. An entry is
-- never added twice: a work the operator later removes stays removed. An entry
-- whose last attempt hit a transient error ('error') or that the operator
-- queued again ('retry') is tried on the next sync.
CREATE TABLE IF NOT EXISTS import_list_item (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    catalogue_id TEXT,
    manga_id TEXT,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, account, external_id)
);

-- Books a publisher has on sale or has announced, one row per edition and
-- medium. The date is the publisher's; an unknown date stays NULL.
CREATE TABLE IF NOT EXISTS published_work (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    work_id TEXT NOT NULL,
    collection_id TEXT NOT NULL,
    unit TEXT NOT NULL,
    number TEXT NOT NULL,
    edition TEXT NOT NULL,
    edition_name TEXT NOT NULL,
    medium TEXT NOT NULL,
    language TEXT NOT NULL,
    title TEXT NOT NULL,
    publisher TEXT NOT NULL,
    release_date TEXT,
    isbn TEXT,
    url TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, source, work_id, collection_id)
);

CREATE TABLE IF NOT EXISTS published_work_check (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, source)
);

-- What comes out in which language, and when. The state (announced, released,
-- wanted, grabbed, imported) is derived; see release_slots.py.
CREATE TABLE IF NOT EXISTS release_slot (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    unit TEXT NOT NULL,
    number TEXT NOT NULL,
    language TEXT NOT NULL,
    edition TEXT NOT NULL,
    release_date TEXT,
    date_source TEXT NOT NULL,
    confidence TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, unit, number, language, edition)
);

CREATE INDEX IF NOT EXISTS idx_release_slot_date ON release_slot(release_date);

CREATE INDEX IF NOT EXISTS idx_metadata_source_manga
    ON metadata_source_record(manga_id, entity_type, entity_key);

CREATE INDEX IF NOT EXISTS idx_series_metadata_enriched
    ON series_metadata(last_enriched_at);

CREATE INDEX IF NOT EXISTS idx_series_artwork_candidate_manga
    ON series_artwork_candidate(manga_id, is_automatic, source_priority, score);

CREATE INDEX IF NOT EXISTS idx_author_due
    ON author(merged_into, next_refresh_at);

CREATE INDEX IF NOT EXISTS idx_author_alias_name
    ON author_alias(normalized_name);

CREATE INDEX IF NOT EXISTS idx_author_work_catalogue
    ON author_work(catalogue_id, author_id);

CREATE INDEX IF NOT EXISTS idx_manga_author_author
    ON manga_author(author_id, manga_id);
"""


# Increment whenever initialize adds or changes a schema migration. The marker is
# committed only after initialization succeeds; upgrades are backed up beforehand.
SCHEMA_VERSION = 32


# While an upgrade runs, the file holds ``new version * this + old version``.
# Every version that is not the new one refuses such a file, and a start after
# an interruption knows that the backup from before the upgrade exists.
UPGRADE_UNDER_WAY = 1000


class DatabaseTooNew(RuntimeError):
    """The database was upgraded by a later Tankarr than this one."""

    def __init__(self, found: int):
        super().__init__(
            f"This database uses schema version {found}, but Tankarr {__version__} "
            f"only supports up to version {SCHEMA_VERSION}. Nothing was changed. "
            "Start the newer Tankarr version again, or restore the backup taken "
            "before the upgrade and start this version with it."
        )


class DatabaseSchema:
    """Creates and upgrades the tables of ``Database``, in one fixed order."""

    def refuse_newer_schema(self) -> None:
        """Raise before anything is written if a later version owns the file."""

        if not self.path.exists():
            return
        # A read-only connection does not even checkpoint the write-ahead log.
        connection = sqlite3.connect(
            f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=30
        )
        try:
            found = connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()
        if found >= UPGRADE_UNDER_WAY:
            found //= UPGRADE_UNDER_WAY
        if found > SCHEMA_VERSION:
            raise DatabaseTooNew(found)

    def initialize(self, *, before_migration: Callable[[], Any] | None = None) -> None:
        self.refuse_newer_schema()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            previous_version = connection.execute("PRAGMA user_version").fetchone()[0]
            existing = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
            ).fetchone()
            interrupted = previous_version >= UPGRADE_UNDER_WAY
            if interrupted:
                previous_version %= UPGRADE_UNDER_WAY
            elif existing and previous_version < SCHEMA_VERSION:
                # A file that cannot be written fails here, before another
                # backup pushes out an older one.
                connection.execute(f"PRAGMA user_version={previous_version}")
                if before_migration is not None:
                    before_migration()
                else:
                    from tankarr.backups import DatabaseBackups

                    DatabaseBackups(
                        self.path, self.path.parent / "backups", retain=7
                    ).create()
            if interrupted or (existing and previous_version < SCHEMA_VERSION):
                under_way = SCHEMA_VERSION * UPGRADE_UNDER_WAY + previous_version
                connection.execute(f"PRAGMA user_version={under_way}")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(SCHEMA)
            connection.executescript(SLOT_EVENT_TABLE)
            connection.executescript(QUALITY_PROFILE_TABLE)
            connection.executescript(USER_TABLES)
            connection.executescript(ANILIST_TABLES)
            self._migrate_personal_tables(connection)
            connection.executescript(REQUEST_TABLES)
            for column in REQUEST_COLUMNS:
                self._ensure_column(
                    connection, "title_request", column, "INTEGER NOT NULL DEFAULT 0"
                )
            connection.executescript(RULE_TABLE)
            connection.executescript(OUTBOX_TABLES)
            connection.executescript(DISMISSED_TABLE)
            connection.executescript(READING_LIST_TABLE)
            connection.executescript(SERIES_SETUP_TABLE)
            # Jobs created before the ledger existed are Tankarr's torrents too.
            connection.execute(
                "INSERT OR IGNORE INTO torrent_ledger (info_hash, added_at) "
                "SELECT info_hash, created_at FROM torrent_download"
            )
            # Rebuilds the table, so it runs before any column is added to it.
            self._migrate_download_job_table(connection)
            # Translation is the global Settings switch only. Older databases
            # stored a per-series opt-in and language list that nothing reads.
            self._drop_column(connection, "manga", "translation_enabled")
            self._drop_column(connection, "manga", "translation_source_languages")
            self._ensure_column(connection, "manga", "reader_mode_override", "TEXT")
            self._ensure_column(
                connection, "manga", "reader_direction_override", "TEXT"
            )
            self._ensure_column(connection, "manga", "category_override", "TEXT")
            self._ensure_column(
                connection,
                "manga",
                "library_root_id",
                "TEXT REFERENCES library_root(id)",
            )
            self._ensure_column(
                connection,
                "manga",
                "assemble_books_automatically",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(connection, "chapter_release", "assembled_from", "TEXT")
            self._ensure_column(connection, "chapter_release", "verified_book", "TEXT")
            self._ensure_column(
                connection,
                "manga",
                "monitor_initialized",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(connection, "manga", "last_checked_at", "TEXT")
            self._ensure_column(
                connection,
                "chapter_release",
                "release_unit",
                "TEXT NOT NULL DEFAULT 'chapter'",
            )
            self._ensure_column(
                connection, "manga", "monitor_specials", "INTEGER NOT NULL DEFAULT 0"
            )
            self._ensure_column(connection, "manga", "series_unit_override", "TEXT")
            # Why an automatic unit switch chose volumes. An operator choice
            # stores {"operator": true} so a later pass does not undo it.
            self._ensure_column(connection, "manga", "series_unit_strategy", "TEXT")
            self._ensure_column(connection, "manga", "preferred_source_key", "TEXT")
            self._ensure_column(connection, "manga", "quality_profile_id", "INTEGER")
            # A part of a split chapter remembers the chapter it belongs to,
            # so the parts are replaced by the whole and retired together.
            self._ensure_column(
                connection, "page_quality", "whole_chapter", "TEXT NOT NULL DEFAULT ''"
            )
            # A replacement names the file it supersedes and deletes it only
            # once it has itself passed every gate (ONE PIECE 554, live: the
            # old file went first, the replacement was refused, the chapter
            # was gone). An operator may also accept a short chapter.
            self._ensure_column(
                connection, "download_job", "supersedes_chapter_id", "TEXT"
            )
            self._ensure_column(
                connection,
                "download_job",
                "quality_override",
                "INTEGER NOT NULL DEFAULT 0",
            )
            # page_quality gained a second axis after its table already
            # existed in the field: shape, alongside how much a chapter
            # carries. CREATE TABLE IF NOT EXISTS cannot add it.
            self._ensure_column(
                connection,
                "page_quality",
                "measured_pages",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(
                connection, "page_quality", "median_aspect", "REAL NOT NULL DEFAULT 0"
            )
            self._ensure_column(
                connection, "page_quality", "refusal_kind", "TEXT NOT NULL DEFAULT ''"
            )
            self._repair_year_fraction_labels(connection)
            self._remeasure_page_quality_if_needed(connection)
            self._ensure_column(
                connection,
                "torrent_download",
                "protocol",
                "TEXT NOT NULL DEFAULT 'torrent'",
            )
            self._ensure_column(connection, "torrent_download", "client_id", "TEXT")
            # The operator's pick of which books to take, so a resumed or
            # automatic import obeys it instead of taking the whole pack.
            self._ensure_column(
                connection, "torrent_download", "selected_paths_json", "TEXT"
            )
            self._ensure_column(connection, "torrent_download", "assigned_json", "TEXT")
            self._ensure_column(connection, "chapter_release", "source_key", "TEXT")
            self._ensure_column(connection, "chapter_release", "source_name", "TEXT")
            self._ensure_column(connection, "chapter_release", "source_chapter", "TEXT")
            self._ensure_column(
                connection, "chapter_release", "edition_chapter", "TEXT"
            )
            self._ensure_column(
                connection, "chapter_release", "canonical_chapter", "TEXT"
            )
            self._ensure_column(
                connection, "chapter_release", "primary_chapter", "TEXT"
            )
            self._ensure_column(
                connection,
                "manga_release_source",
                "source_role",
                "TEXT NOT NULL DEFAULT 'alternative'",
            )
            # What the source itself says about the work's publication
            # ("On hiatus" on Webtoons while the catalogue still says ongoing).
            self._ensure_column(
                connection, "manga_release_source", "publication_status", "TEXT"
            )
            self._ensure_column(
                connection,
                "chapter_release",
                "numbering_status",
                "TEXT NOT NULL DEFAULT 'mapped'",
            )
            self._ensure_column(
                connection,
                "chapter_release",
                "numbering_method",
                "TEXT NOT NULL DEFAULT 'legacy'",
            )
            self._ensure_column(
                connection,
                "chapter_release",
                "numbering_confidence",
                "REAL NOT NULL DEFAULT 0.5",
            )
            self._ensure_column(
                connection,
                "chapter_release",
                "numbering_evidence_json",
                "TEXT NOT NULL DEFAULT '{}'",
            )
            self._ensure_column(
                connection,
                "chapter_release",
                "numbering_version",
                "INTEGER NOT NULL DEFAULT 0",
            )
            connection.execute(
                """
                UPDATE chapter_release
                SET release_unit='volume',
                    numbering_status='mapped',
                    numbering_method='volume_identity',
                    numbering_confidence=1.0
                WHERE release_unit='chapter'
                  AND (chapter IS NULL OR trim(chapter)='')
                  AND (source_chapter IS NULL OR trim(source_chapter)='')
                  AND volume IS NOT NULL AND trim(volume)!=''
                """
            )
            connection.execute(
                "UPDATE chapter_release SET source_chapter=chapter "
                "WHERE source_chapter IS NULL AND chapter IS NOT NULL"
            )
            connection.execute(
                "UPDATE chapter_release SET edition_chapter=source_chapter "
                "WHERE edition_chapter IS NULL AND source_chapter IS NOT NULL"
            )
            connection.execute(
                "UPDATE chapter_release SET canonical_chapter=chapter "
                "WHERE canonical_chapter IS NULL AND chapter IS NOT NULL "
                "AND numbering_status='mapped'"
            )
            connection.execute(
                "UPDATE chapter_release SET primary_chapter=canonical_chapter "
                "WHERE primary_chapter IS NULL AND canonical_chapter IS NOT NULL "
                "AND numbering_status='mapped'"
            )
            self._ensure_column(connection, "manga", "last_check_error", "TEXT")
            self._ensure_column(connection, "manga", "primary_source_error", "TEXT")
            self._ensure_column(
                connection, "manga", "primary_source_error_since", "TEXT"
            )
            self._ensure_column(
                connection, "manga_release_source", "error_since", "TEXT"
            )
            if previous_version < 3:
                connection.execute(
                    "UPDATE manga_release_source "
                    "SET error_since=COALESCE(last_checked_at, ?) "
                    "WHERE error_since IS NULL AND trim(COALESCE(last_error, ''))<>''",
                    (utc_now(),),
                )
            self._ensure_column(connection, "manga", "metadata_title", "TEXT")
            self._ensure_column(connection, "manga", "title_override", "TEXT")
            self._ensure_column(connection, "manga", "authors_override_json", "TEXT")
            self._ensure_column(
                connection,
                "source_failure",
                "transient_failures",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(connection, "manga", "manual_metadata_json", "TEXT")
            self._ensure_column(connection, "manga", "status", "TEXT")
            self._ensure_column(connection, "manga", "status_override", "TEXT")
            self._ensure_column(connection, "manga", "library_status_override", "TEXT")
            for name, kind in (
                ("verified_chapter_count", "INTEGER"),
                ("verified_chapter_source", "TEXT"),
                ("verified_chapter_checked_at", "TEXT"),
            ):
                self._ensure_column(connection, "manga", name, kind)
            self._ensure_column(
                connection, "manga", "expected_count_override", "INTEGER"
            )
            # How many books the edition on disk has when it is not the
            # catalogue's (a Viz omnibus run against a tankobon map): owned
            # books then cover chapters by an even split (see chapter_mapping).
            self._ensure_column(connection, "manga", "edition_book_count", "INTEGER")
            self._ensure_column(
                connection, "manga", "expected_count_unit_override", "TEXT"
            )
            self._ensure_column(connection, "manga", "year", "INTEGER")
            self._ensure_column(connection, "manga", "last_volume", "TEXT")
            self._ensure_column(connection, "manga", "last_chapter", "TEXT")
            self._ensure_column(
                connection,
                "manga",
                "available_languages_json",
                "TEXT NOT NULL DEFAULT '[]'",
            )
            self._ensure_column(
                connection,
                "manga",
                "external_correlations_json",
                "TEXT NOT NULL DEFAULT '[]'",
            )
            self._ensure_column(
                connection,
                "manga",
                "creator_links_json",
                "TEXT NOT NULL DEFAULT '[]'",
            )
            self._ensure_column(connection, "manga", "source_url", "TEXT")
            self._ensure_column(
                connection, "manga", "monitor_mode", "TEXT NOT NULL DEFAULT 'none'"
            )
            self._ensure_column(
                connection,
                "manga",
                "future_monitoring_allowed",
                "INTEGER NOT NULL DEFAULT 1",
            )
            self._ensure_column(
                connection,
                "manga",
                "future_monitoring_reason",
                "TEXT NOT NULL DEFAULT ''",
            )
            self._ensure_column(connection, "chapter_release", "pages", "INTEGER")
            self._ensure_column(connection, "chapter_release", "version", "INTEGER")
            self._ensure_column(connection, "chapter_release", "library_sha256", "TEXT")
            self._ensure_column(
                connection, "chapter_release", "local_import_sha256", "TEXT"
            )
            self._ensure_column(
                connection,
                "deletion_operation",
                "disposition",
                "TEXT NOT NULL DEFAULT 'delete'",
            )
            self._ensure_column(
                connection, "deletion_operation", "replacement_chapter_id", "TEXT"
            )
            self._ensure_column(
                connection, "deletion_operation", "replacement_sha256", "TEXT"
            )
            self._ensure_column(
                connection,
                "deletion_operation",
                "library_paths_json",
                "TEXT NOT NULL DEFAULT '[]'",
            )
            self._ensure_column(
                connection,
                "deletion_operation",
                "komga_attempts",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(
                connection, "deletion_operation", "komga_last_error", "TEXT"
            )
            self._ensure_column(
                connection, "chapter_release", "monitored", "INTEGER NOT NULL DEFAULT 1"
            )
            self._ensure_column(
                connection, "manga", "provider", "TEXT NOT NULL DEFAULT 'mangadex'"
            )
            self._ensure_column(connection, "manga", "source_name", "TEXT")
            self._ensure_column(connection, "manga", "source_id", "TEXT")
            self._backfill_provider_metadata_correlations(connection)
            connection.execute(
                """
                UPDATE manga
                SET cover_url = replace(cover_url, '/api/covers/', '/api/covers/mangadex/')
                WHERE cover_url LIKE '/api/covers/%'
                  AND cover_url NOT LIKE '/api/covers/mangadex/%'
                  AND cover_url NOT LIKE '/api/covers/mangapill/%'
                  AND cover_url NOT LIKE '/api/covers/local/%'
                """
            )
            for name, kind in (
                ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                ("next_retry_at", "REAL NOT NULL DEFAULT 0"),
                ("failure_code", "TEXT NOT NULL DEFAULT ''"),
                ("failure_scope", "TEXT NOT NULL DEFAULT ''"),
            ):
                self._ensure_column(connection, "download_job", name, kind)
            if previous_version < 7:
                connection.execute(
                    "UPDATE download_job SET failure_code=substr(message, 1, instr(message, ':')-1) "
                    "WHERE status='failed' AND instr(message, ':') > 0"
                )
                for row in connection.execute(
                    "SELECT id, message FROM download_job "
                    "WHERE message LIKE 'Source unreachable (attempt %'"
                ).fetchall():
                    match = re.search(r"attempt (\d+)/", row["message"])
                    if match:
                        connection.execute(
                            "UPDATE download_job SET retry_count=?, "
                            "failure_code='ProviderUnavailableError', "
                            "failure_scope='service' WHERE id=?",
                            (int(match.group(1)), row["id"]),
                        )
            self._ensure_column(
                connection,
                "download_job",
                "origin",
                "TEXT NOT NULL DEFAULT 'automatic'",
            )
            self._ensure_column(connection, "download_job", "planned_path", "TEXT")
            self._ensure_column(connection, "torrent_download", "indexer", "TEXT")
            self._ensure_column(connection, "author", "display_name_override", "TEXT")
            # Organization checks historical paths for every owned chapter;
            # the active-job partial index cannot serve all-status lookups.
            # Create this after legacy migrations that can rebuild the table.
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_download_job_chapter "
                "ON download_job(chapter_id)"
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_download_job_active_chapter
                ON download_job(chapter_id)
                WHERE status IN ('queued','running','downloading','packaging','importing')
                """
            )
            connection.execute(
                "UPDATE download_job SET status='queued', message='Recovered after restart' "
                "WHERE status IN ('running', 'downloading', 'packaging', 'importing')"
            )
            connection.execute(
                "UPDATE torrent_download SET status='queued', "
                "message='Recovered after restart', updated_at=? "
                "WHERE status IN ('adding', 'importing')",
                (utc_now(),),
            )
            # A restart is the usual cure for a local fault: try again at once.
            connection.execute(
                "UPDATE download_job SET next_retry_at=0 "
                "WHERE status='queued' AND failure_scope='local'"
            )
            self._ensure_column(connection, "release_block", "expires_at", "REAL")
            self._ensure_column(
                connection,
                "torrent_download",
                "failure_scope",
                "TEXT NOT NULL DEFAULT ''",
            )
            self._ensure_column(
                connection,
                "torrent_download",
                "failure_count",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(
                connection, "torrent_download", "metadata_since", "TEXT"
            )
            self._ensure_column(connection, "torrent_download", "stalled_since", "TEXT")
            # The owned file this download may replace, and the release that
            # an imported file came from.
            self._ensure_column(connection, "torrent_download", "replaces_json", "TEXT")
            self._ensure_column(connection, "chapter_release", "acquired_json", "TEXT")
            if previous_version < 16:
                self._clear_blocks_without_release_fault(connection)
            self._retire_direct_providers(connection)
            self._reconcile_all_numbering_connection(connection)
            # Older multi-provider builds silently routed an unavailable remote
            # provider through LocalProvider. Those infrastructure failures were
            # then persisted as release-specific blocks, preventing every source
            # for the logical chapter from being retried. They carry no evidence
            # about the release itself and must not survive an upgrade.
            connection.execute(
                "DELETE FROM release_block WHERE reason IN (?, ?)",
                (
                    "Local series have no remote source",
                    "RuntimeError: Local series have no remote source",
                ),
            )
            connection.execute(
                "DELETE FROM source_failure WHERE last_reason IN (?, ?)",
                (
                    "Local series have no remote source",
                    "RuntimeError: Local series have no remote source",
                ),
            )
            connection.execute(
                "DELETE FROM source_health WHERE last_reason IN (?, ?)",
                (
                    "Local series have no remote source",
                    "RuntimeError: Local series have no remote source",
                ),
            )
            # Copy stored per series before the wording changed; the reason
            # is a stable hint, not history, so old rows adopt the new text.
            for previous in (
                "Local series have no remote source",
                "No download source linked yet; use Interactive search or Map source",
            ):
                connection.execute(
                    "UPDATE manga SET future_monitoring_reason=? "
                    "WHERE future_monitoring_reason=?",
                    ("No download source linked yet", previous),
                )
            self._ensure_column(
                connection, "chapter_release", "library_added_at", "TEXT"
            )
            self._ensure_column(
                connection,
                "chapter_release",
                "library_added_estimated",
                "INTEGER NOT NULL DEFAULT 0",
            )
            if previous_version < 15:
                providers = sorted(
                    EXTERNAL_IMPORT_PROVIDERS | {"local", ADOPTED_PROVIDER}
                )
                placeholders = ",".join("?" for _ in providers)
                connection.execute(
                    f"""
                    UPDATE chapter_release AS c
                    SET library_added_at = CASE
                        WHEN provider IN ({placeholders}) THEN first_seen_at
                        ELSE (SELECT MIN(j.updated_at) FROM download_job j
                              WHERE j.chapter_id=c.id AND j.manga_id=c.manga_id
                                AND j.status='completed')
                        END
                    WHERE downloaded=1 AND library_added_at IS NULL
                    """,
                    providers,
                )
                connection.execute(
                    f"""UPDATE chapter_release SET library_added_estimated=1
                        WHERE downloaded=1 AND library_added_at IS NOT NULL
                        AND provider NOT IN ({placeholders})""",
                    providers,
                )
            connection.execute(
                """CREATE TRIGGER IF NOT EXISTS chapter_library_insert
                   AFTER INSERT ON chapter_release
                   WHEN NEW.downloaded=1 AND NEW.library_added_at IS NULL
                   BEGIN
                     UPDATE chapter_release SET library_added_at=NEW.first_seen_at
                     WHERE id=NEW.id;
                   END"""
            )
            connection.execute(
                """CREATE TRIGGER IF NOT EXISTS chapter_library_transition
                   AFTER UPDATE OF downloaded ON chapter_release
                   WHEN OLD.downloaded <> NEW.downloaded
                   BEGIN
                     UPDATE chapter_release
                     SET library_added_at=CASE WHEN NEW.downloaded=1 THEN NEW.updated_at END,
                         library_added_estimated=0
                     WHERE id=NEW.id;
                   END"""
            )
            install_slot_history(connection, own=("local", ADOPTED_PROVIDER))
            install_revision_triggers(connection)
            install_status_revision_triggers(connection)
            if previous_version < SCHEMA_VERSION:
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @staticmethod
    def _clear_blocks_without_release_fault(connection: sqlite3.Connection) -> None:
        """Undo, once, the blocks that local faults and outages left behind.

        Only a stored reason that clearly names such a fault counts; any other
        block stays for the operator to judge.
        """

        from tankarr.failures import stored_failure_blames_no_release

        for select, repair in (
            (
                "SELECT chapter_id, reason FROM release_block",
                "DELETE FROM release_block WHERE chapter_id=?",
            ),
            (
                "SELECT info_hash, reason FROM release_blocklist",
                "DELETE FROM release_blocklist WHERE info_hash=?",
            ),
            (
                "SELECT id, message FROM torrent_download WHERE status='failed'",
                "UPDATE torrent_download SET failure_scope='service', "
                "failure_count=1 WHERE id=?",
            ),
        ):
            wrong = [
                (key,)
                for key, reason in connection.execute(select).fetchall()
                if stored_failure_blames_no_release(reason)
            ]
            connection.executemany(repair, wrong)
            if wrong:
                logger.info("Repaired %s wrong blocks: %s", len(wrong), repair)

    @staticmethod
    def _retire_direct_providers(connection: sqlite3.Connection) -> None:
        """Series added through the removed MangaDex/MangaPill adapters become
        catalogue works: files and downloaded rows stay, undownloaded rows and
        mappings that could only be fetched through those adapters go."""

        retired = ("mangadex", "mangapill")
        placeholders = ",".join("?" for _ in retired)
        connection.execute(
            f"""
            UPDATE manga
            SET provider='catalogue',
                cover_url=CASE
                    WHEN cover_url LIKE '/api/covers/mangadex/%'
                      OR cover_url LIKE '/api/covers/mangapill/%'
                    THEN NULL ELSE cover_url END,
                updated_at=?
            WHERE provider IN ({placeholders})
            """,
            (utc_now(), *retired),
        )
        connection.execute(
            f"DELETE FROM manga_release_source WHERE provider IN ({placeholders})",
            retired,
        )
        active = ("queued", "running", "downloading", "packaging", "importing")
        connection.execute(
            f"""
            DELETE FROM download_job
            WHERE status NOT IN ({",".join("?" for _ in active)})
              AND chapter_id IN (
                SELECT id FROM chapter_release
                WHERE provider IN ({placeholders}) AND downloaded=0
              )
            """,
            (*active, *retired),
        )
        connection.execute(
            f"""
            DELETE FROM chapter_release
            WHERE provider IN ({placeholders}) AND downloaded=0
              AND id NOT IN (SELECT chapter_id FROM download_job)
            """,
            retired,
        )

    @classmethod
    def _backfill_provider_metadata_correlations(
        cls, connection: sqlite3.Connection
    ) -> None:
        """Migrate exact identities captured by builds predating the table."""

        now = utc_now()
        rows = connection.execute(
            "SELECT id, provider, external_correlations_json FROM manga"
        ).fetchall()
        for row in rows:
            try:
                correlations = json.loads(row["external_correlations_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(correlations, list):
                continue
            cls._merge_provider_metadata_correlations(
                connection,
                manga_id=str(row["id"]),
                origin_provider=str(row["provider"] or "mangadex"),
                correlations=correlations,
                now=now,
            )

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        definition: str,
    ) -> None:
        columns = {
            str(row["name"])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @staticmethod
    def _drop_column(
        connection: sqlite3.Connection,
        table: str,
        column: str,
    ) -> None:
        columns = {
            str(row["name"])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            return
        connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")

    @staticmethod
    def _remeasure_page_quality_if_needed(connection: sqlite3.Connection) -> int:
        """Forget every measurement taken by an older method.

        The numbers changed meaning (spreads now count as two pages), so a
        row measured before and one measured after cannot share a baseline.
        The audit rebuilds them, 800 files a pass. Releases blocked only for
        being un-sliced strips are unblocked too: strips are now cut into
        pages at import instead of refused.
        """

        from tankarr.page_quality import MEASURE_VERSION

        row = connection.execute(
            "SELECT value FROM setting WHERE key=?", ("page_quality_measure_version",)
        ).fetchone()
        if row is not None and str(row["value"]) == MEASURE_VERSION:
            return 0
        forgotten = connection.execute("DELETE FROM page_quality").rowcount
        connection.execute(
            "DELETE FROM release_block WHERE reason LIKE '%taller than they are wide%'"
        )
        connection.execute(
            """
            INSERT INTO setting (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            ("page_quality_measure_version", MEASURE_VERSION, utc_now()),
        )
        return int(forgotten or 0)

    @staticmethod
    def _repair_year_fraction_labels(connection: sqlite3.Connection) -> int:
        """Undo volume/chapter labels that swallowed a year as a decimal.

        ``Tokyopop.Princess.Ai.Vol.03.2020`` was once parsed as volume
        ``3.202``: three books on disk named ``v001.202`` that cover none of
        the volumes the work is known to have. The parser now refuses a
        fractional part of three or more digits (no volume or chapter is
        numbered that finely); this puts the same rule to the rows written
        before it existed, and the organization pass then renames the files
        and their ComicInfo to match. Idempotent: a repaired label no longer
        matches.
        """

        repaired = 0
        for column in ("volume", "chapter"):
            rows = connection.execute(
                f"SELECT id, {column} FROM chapter_release "
                f"WHERE {column} GLOB '*.[0-9][0-9][0-9]*'"
            ).fetchall()
            for row in rows:
                raw = str(row[column])
                whole, _dot, fraction = raw.partition(".")
                if not fraction.isdigit() or len(fraction) < 3:
                    continue
                connection.execute(
                    f"UPDATE chapter_release SET {column}=? WHERE id=?",
                    (whole.lstrip("0") or "0", row["id"]),
                )
                repaired += 1
        return repaired

    @staticmethod
    def _migrate_personal_tables(connection: sqlite3.Connection) -> None:
        """Give bookmarks and dismissed alerts of the time before accounts to
        the first administrator. The primary key changes, so the tables are
        built again; both move in one transaction."""

        old = [
            table
            for table in ("reader_bookmark", "dismissed_alert")
            if "user_id"
            not in {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
            }
        ]
        if not old:
            return
        connection.execute("BEGIN IMMEDIATE")
        for table in old:
            connection.execute(f"ALTER TABLE {table} RENAME TO {table}_before_users")
            definition = SCHEMA.index(f"CREATE TABLE IF NOT EXISTS {table} (")
            connection.execute(SCHEMA[definition : SCHEMA.index(";", definition)])
            columns = ", ".join(
                row["name"]
                for row in connection.execute(
                    f"PRAGMA table_info({table}_before_users)"
                )
            )
            connection.execute(
                f"INSERT INTO {table} (user_id, {columns}) "
                f"SELECT {OWNER_ID}, {columns} FROM {table}_before_users"
            )
            connection.execute(f"DROP TABLE {table}_before_users")
        connection.commit()

    @staticmethod
    def _migrate_download_job_table(connection: sqlite3.Connection) -> None:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='download_job'"
        ).fetchone()
        table_sql = str(row["sql"] or "") if row else ""
        normalized = "".join(table_sql.lower().split())
        if "unique(chapter_id,status)" not in normalized:
            return
        connection.execute(
            """
            CREATE TABLE download_job_migrated (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                manga_id TEXT NOT NULL,
                chapter_id TEXT NOT NULL,
                requested_language TEXT NOT NULL,
                status TEXT NOT NULL,
                progress REAL NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                result_path TEXT,
                language_evidence_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO download_job_migrated
                (id, manga_id, chapter_id, requested_language, status, progress,
                 message, result_path, language_evidence_json, created_at, updated_at)
            SELECT id, manga_id, chapter_id, requested_language, status, progress,
                   message, result_path, language_evidence_json, created_at, updated_at
            FROM download_job
            """
        )
        connection.execute("DROP TABLE download_job")
        connection.execute("ALTER TABLE download_job_migrated RENAME TO download_job")
        # Dropping the table took the index SCHEMA had just created with it.
        connection.execute(
            "CREATE INDEX idx_download_job_status_manga "
            "ON download_job(status, manga_id)"
        )
