BEGIN TRANSACTION;
CREATE TABLE adopted_file (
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
CREATE TABLE author (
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
CREATE TABLE author_alias (
    author_id TEXT NOT NULL REFERENCES author(id) ON DELETE CASCADE,
    normalized_name TEXT NOT NULL,
    name TEXT NOT NULL,
    source_url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (author_id, normalized_name)
);
CREATE TABLE author_merge (
    source_author_id TEXT PRIMARY KEY REFERENCES author(id),
    target_author_id TEXT NOT NULL REFERENCES author(id),
    reason TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    merged_at TEXT NOT NULL
);
CREATE TABLE author_work (
    author_id TEXT NOT NULL REFERENCES author(id) ON DELETE CASCADE,
    catalogue_id TEXT NOT NULL REFERENCES mangabaka_work(catalogue_id) ON DELETE CASCADE,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (author_id, catalogue_id)
);
CREATE TABLE book_page_signatures (
    library_sha256 TEXT PRIMARY KEY,
    pages INTEGER NOT NULL DEFAULT 0,
    signatures TEXT NOT NULL DEFAULT '',
    computed_at TEXT NOT NULL
);
CREATE TABLE chapter_content_alignment (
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
CREATE TABLE chapter_release (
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
, assembled_from TEXT, verified_book TEXT, release_unit TEXT NOT NULL DEFAULT 'chapter', source_key TEXT, source_name TEXT, monitored INTEGER NOT NULL DEFAULT 1, library_added_at TEXT, library_added_estimated INTEGER NOT NULL DEFAULT 0);
INSERT INTO "chapter_release" VALUES('book-1-1','series-1','1',NULL,NULL,NULL,NULL,NULL,'mapped','volume_identity',1.0,'{}',0,'','en','local','[]','2026-01-01T00:00:00+00:00','',20,1,1,'/library/Example 1/v1.cbz',NULL,NULL,'2026-12-25T21:48:18.756871+00:00','2026-12-25T21:48:18.757436+00:00',NULL,NULL,'volume','local',NULL,1,'2026-12-25T21:48:18.757436+00:00',0);
INSERT INTO "chapter_release" VALUES('book-1-2','series-1','2',NULL,NULL,NULL,NULL,NULL,'mapped','volume_identity',1.0,'{}',0,'','en','local','[]','2026-01-01T00:00:00+00:00','',20,1,1,'/library/Example 1/v2.cbz',NULL,NULL,'2026-12-25T21:48:18.756871+00:00','2026-12-25T21:48:18.757687+00:00',NULL,NULL,'volume','local',NULL,1,'2026-12-25T21:48:18.757687+00:00',0);
INSERT INTO "chapter_release" VALUES('book-2-1','series-2','1',NULL,NULL,NULL,NULL,NULL,'mapped','volume_identity',1.0,'{}',0,'','en','local','[]','2026-01-01T00:00:00+00:00','',20,1,1,'/library/Example 2/v1.cbz',NULL,NULL,'2026-12-25T21:48:18.757896+00:00','2026-12-25T21:48:18.758103+00:00',NULL,NULL,'volume','local',NULL,1,'2026-12-25T21:48:18.758103+00:00',0);
INSERT INTO "chapter_release" VALUES('book-2-2','series-2','2',NULL,NULL,NULL,NULL,NULL,'mapped','volume_identity',1.0,'{}',0,'','en','local','[]','2026-01-01T00:00:00+00:00','',20,1,1,'/library/Example 2/v2.cbz',NULL,NULL,'2026-12-25T21:48:18.757896+00:00','2026-12-25T21:48:18.758168+00:00',NULL,NULL,'volume','local',NULL,1,'2026-12-25T21:48:18.758168+00:00',0);
CREATE TABLE deletion_operation (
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
CREATE TABLE dismissed_alert (
    key TEXT PRIMARY KEY,
    signature TEXT NOT NULL,
    dismissed_at TEXT NOT NULL
);
INSERT INTO "dismissed_alert" VALUES('failed_jobs','12 failed downloads','2026-12-25T21:48:18.758335+00:00');
CREATE TABLE download_job (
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
, supersedes_chapter_id TEXT, quality_override INTEGER NOT NULL DEFAULT 0, retry_count INTEGER NOT NULL DEFAULT 0, next_retry_at REAL NOT NULL DEFAULT 0, failure_code TEXT NOT NULL DEFAULT '', failure_scope TEXT NOT NULL DEFAULT '');
CREATE TABLE import_list_item (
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
CREATE TABLE indexer_offer (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    volume TEXT NOT NULL,
    protocol TEXT NOT NULL,
    title TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, volume, protocol, title)
);
CREATE TABLE manga (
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
, monitor_specials INTEGER NOT NULL DEFAULT 0, series_unit_override TEXT, series_unit_strategy TEXT, preferred_source_key TEXT, edition_book_count INTEGER, provider TEXT NOT NULL DEFAULT 'mangadex');
INSERT INTO "manga" VALUES('series-1','Example 1',NULL,NULL,NULL,NULL,'',NULL,'[]','[]',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'["en"]','[]',NULL,NULL,NULL,NULL,NULL,NULL,'en','none',1,'',0,0,0,0,NULL,NULL,NULL,NULL,'2026-12-25T21:48:18.756377+00:00','2026-12-25T21:48:18.756377+00:00',0,NULL,NULL,NULL,NULL,'local');
INSERT INTO "manga" VALUES('series-2','Example 2',NULL,NULL,NULL,NULL,'',NULL,'[]','[]',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'["en"]','[]',NULL,NULL,NULL,NULL,NULL,NULL,'en','none',1,'',0,0,0,0,NULL,NULL,NULL,NULL,'2026-12-25T21:48:18.757754+00:00','2026-12-25T21:48:18.757754+00:00',0,NULL,NULL,NULL,NULL,'local');
CREATE TABLE manga_author (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    author_id TEXT NOT NULL REFERENCES author(id),
    credited_names_json TEXT NOT NULL DEFAULT '[]',
    roles_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, author_id)
);
CREATE TABLE manga_release_source (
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
    updated_at TEXT NOT NULL, publication_status TEXT,
    PRIMARY KEY (manga_id, provider, provider_manga_id)
);
CREATE TABLE mangabaka_work (
    catalogue_id TEXT PRIMARY KEY,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE match_review (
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
CREATE TABLE metadata_manual_correlation (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, source)
);
CREATE TABLE metadata_provider_correlation (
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
CREATE TABLE metadata_source_record (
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
CREATE TABLE metadata_sync_state (
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    payload_sha256 TEXT,
    artwork_sha256 TEXT,
    synced_at TEXT NOT NULL,
    last_error TEXT,
    PRIMARY KEY (target_kind, target_id)
);
CREATE TABLE numbering_reconciliation (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL
);
CREATE TABLE page_quality (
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
, whole_chapter TEXT NOT NULL DEFAULT '');
CREATE TABLE publication_pause (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    paused INTEGER NOT NULL DEFAULT 0,
    sources_json TEXT NOT NULL DEFAULT '[]',
    changed_at TEXT NOT NULL
);
CREATE TABLE read_model_revision (table_name TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0);
INSERT INTO "read_model_revision" VALUES('manga',2);
INSERT INTO "read_model_revision" VALUES('chapter_release',12);
INSERT INTO "read_model_revision" VALUES('series_metadata',0);
INSERT INTO "read_model_revision" VALUES('series_chapter_map',0);
INSERT INTO "read_model_revision" VALUES('volume_monitor_override',0);
INSERT INTO "read_model_revision" VALUES('indexer_offer',0);
INSERT INTO "read_model_revision" VALUES('manga_author',0);
INSERT INTO "read_model_revision" VALUES('metadata_source_record',0);
INSERT INTO "read_model_revision" VALUES('manga_release_source',0);
INSERT INTO "read_model_revision" VALUES('wanted_attempt',0);
INSERT INTO "read_model_revision" VALUES('author',0);
INSERT INTO "read_model_revision" VALUES('release_block',0);
INSERT INTO "read_model_revision" VALUES('download_job',0);
INSERT INTO "read_model_revision" VALUES('source_health',0);
INSERT INTO "read_model_revision" VALUES('source_failure',0);
INSERT INTO "read_model_revision" VALUES('status:manga',2);
INSERT INTO "read_model_revision" VALUES('status:chapters',10);
INSERT INTO "read_model_revision" VALUES('status:jobs',0);
INSERT INTO "read_model_revision" VALUES('status:coverage',6);
INSERT INTO "read_model_revision" VALUES('status:alert_rows',2);
INSERT INTO "read_model_revision" VALUES('status:release_sources',0);
CREATE TABLE read_model_series_revision (manga_id TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0);
INSERT INTO "read_model_series_revision" VALUES('series-1',7);
INSERT INTO "read_model_series_revision" VALUES('series-2',7);
CREATE TABLE reader_bookmark (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    chapter_id TEXT NOT NULL REFERENCES chapter_release(id) ON DELETE CASCADE,
    page_index INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
INSERT INTO "reader_bookmark" VALUES('series-1','book-1-2',7,'2026-12-25T21:48:18.758210+00:00');
INSERT INTO "reader_bookmark" VALUES('series-2','book-2-1',3,'2026-12-25T21:48:18.758303+00:00');
CREATE TABLE readonly_library_root (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE release_block (
    chapter_id TEXT PRIMARY KEY REFERENCES chapter_release(id) ON DELETE CASCADE,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
, expires_at REAL);
CREATE TABLE release_blocklist (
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
CREATE TABLE release_numbering_override (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    release_id TEXT PRIMARY KEY REFERENCES chapter_release(id) ON DELETE CASCADE,
    source_chapter TEXT NOT NULL,
    canonical_chapter TEXT NOT NULL,
    evidence TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE release_source_rejection (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    provider_manga_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, provider, provider_manga_id)
);
CREATE TABLE series_artwork_candidate (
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
CREATE TABLE series_artwork_preference (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE series_chapter_map (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    volumes TEXT NOT NULL,
    chapters TEXT NOT NULL,
    exact INTEGER NOT NULL DEFAULT 1,
    release_date TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, source, volumes, chapters)
);
CREATE TABLE series_deletion_request (
    id TEXT PRIMARY KEY,
    manga_id TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_after REAL NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE series_metadata (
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
CREATE TABLE setting (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO "setting" VALUES('page_quality_measure_version','3','2026-12-25T21:48:18.743148+00:00');
CREATE TABLE source_circuit (
    source_key TEXT PRIMARY KEY,
    failures INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0,
    failure_code TEXT NOT NULL DEFAULT ''
);
CREATE TABLE source_failure (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    source_key TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    transient_failures INTEGER NOT NULL DEFAULT 0,
    last_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, source_key)
);
CREATE TABLE source_health (
    source_key TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    ema_success REAL NOT NULL DEFAULT 0.5,
    ema_speed_bps REAL NOT NULL DEFAULT 0,
    last_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE suwayomi_catalogue_touch (
    manga_id INTEGER PRIMARY KEY,
    seen_at TEXT NOT NULL
);
CREATE TABLE torrent_download (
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
    updated_at TEXT NOT NULL, protocol TEXT NOT NULL DEFAULT 'torrent', client_id TEXT, selected_paths_json TEXT, assigned_json TEXT, failure_scope TEXT NOT NULL DEFAULT '', failure_count INTEGER NOT NULL DEFAULT 0, metadata_since TEXT,
    UNIQUE(manga_id, source, source_id)
);
CREATE TABLE torrent_ledger (
    info_hash TEXT PRIMARY KEY,
    added_at TEXT NOT NULL
);
CREATE TABLE translation_discovery (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    cursor INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE translation_job (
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
CREATE TABLE volume_metadata (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    volume_key TEXT NOT NULL,
    data_json TEXT NOT NULL,
    artwork_path TEXT,
    artwork_sha256 TEXT,
    artwork_media_type TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, volume_key)
);
CREATE TABLE volume_monitor_override (
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    volume_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('monitored', 'ignored')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manga_id, volume_key)
);
CREATE TABLE wanted_attempt (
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
CREATE TABLE wanted_search_state (
    manga_id TEXT PRIMARY KEY REFERENCES manga(id) ON DELETE CASCADE,
    last_search_at TEXT,
    next_search_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_found_at TEXT
);
CREATE INDEX idx_chapter_manga_language
    ON chapter_release(manga_id, language, publish_at);
CREATE INDEX idx_manga_release_source_manga
    ON manga_release_source(manga_id, enabled, provider);
CREATE INDEX idx_wanted_attempt_manga
    ON wanted_attempt(manga_id, slot_key);
CREATE INDEX idx_chapter_content_alignment_manga
    ON chapter_content_alignment(manga_id);
CREATE INDEX idx_page_quality_manga
    ON page_quality(manga_id, verdict);
CREATE INDEX idx_release_blocklist_title
    ON release_blocklist(title_key, size_bytes);
CREATE INDEX idx_download_job_status_manga
    ON download_job(status, manga_id);
CREATE INDEX idx_torrent_download_manga
    ON torrent_download(manga_id, updated_at);
CREATE INDEX idx_torrent_download_status
    ON torrent_download(status, updated_at);
CREATE INDEX idx_metadata_source_manga
    ON metadata_source_record(manga_id, entity_type, entity_key);
CREATE INDEX idx_series_metadata_enriched
    ON series_metadata(last_enriched_at);
CREATE INDEX idx_series_artwork_candidate_manga
    ON series_artwork_candidate(manga_id, is_automatic, source_priority, score);
CREATE INDEX idx_author_due
    ON author(merged_into, next_refresh_at);
CREATE INDEX idx_author_alias_name
    ON author_alias(normalized_name);
CREATE INDEX idx_author_work_catalogue
    ON author_work(catalogue_id, author_id);
CREATE INDEX idx_manga_author_author
    ON manga_author(author_id, manga_id);
CREATE INDEX idx_download_job_chapter ON download_job(chapter_id);
CREATE UNIQUE INDEX idx_download_job_active_chapter
                ON download_job(chapter_id)
                WHERE status IN ('queued','running','downloading','packaging','importing')
                ;
CREATE TRIGGER chapter_library_insert
                   AFTER INSERT ON chapter_release
                   WHEN NEW.downloaded=1 AND NEW.library_added_at IS NULL
                   BEGIN
                     UPDATE chapter_release SET library_added_at=NEW.first_seen_at
                     WHERE id=NEW.id;
                   END;
CREATE TRIGGER chapter_library_transition
                   AFTER UPDATE OF downloaded ON chapter_release
                   WHEN OLD.downloaded <> NEW.downloaded
                   BEGIN
                     UPDATE chapter_release
                     SET library_added_at=CASE WHEN NEW.downloaded=1 THEN NEW.updated_at END,
                         library_added_estimated=0
                     WHERE id=NEW.id;
                   END;
CREATE TRIGGER read_model_manga_insert AFTER INSERT ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='manga'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_manga_update AFTER UPDATE ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='manga'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.id, 1 WHERE OLD.id IS NOT NEW.id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_manga_delete AFTER DELETE ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='manga'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; DELETE FROM read_model_series_revision WHERE manga_id=OLD.id;  END;
CREATE TRIGGER read_model_chapter_release_insert AFTER INSERT ON chapter_release  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='chapter_release'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_chapter_release_update AFTER UPDATE ON chapter_release  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='chapter_release'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.manga_id, 1 WHERE OLD.manga_id IS NOT NEW.manga_id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_chapter_release_delete AFTER DELETE ON chapter_release  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='chapter_release'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_series_metadata_insert AFTER INSERT ON series_metadata  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='series_metadata'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_series_metadata_update AFTER UPDATE ON series_metadata  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='series_metadata'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.manga_id, 1 WHERE OLD.manga_id IS NOT NEW.manga_id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_series_metadata_delete AFTER DELETE ON series_metadata  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='series_metadata'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_series_chapter_map_insert AFTER INSERT ON series_chapter_map  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='series_chapter_map'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_series_chapter_map_update AFTER UPDATE ON series_chapter_map  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='series_chapter_map'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.manga_id, 1 WHERE OLD.manga_id IS NOT NEW.manga_id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_series_chapter_map_delete AFTER DELETE ON series_chapter_map  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='series_chapter_map'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_volume_monitor_override_insert AFTER INSERT ON volume_monitor_override  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='volume_monitor_override'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_volume_monitor_override_update AFTER UPDATE ON volume_monitor_override  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='volume_monitor_override'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.manga_id, 1 WHERE OLD.manga_id IS NOT NEW.manga_id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_volume_monitor_override_delete AFTER DELETE ON volume_monitor_override  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='volume_monitor_override'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_indexer_offer_insert AFTER INSERT ON indexer_offer  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='indexer_offer'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_indexer_offer_update AFTER UPDATE ON indexer_offer  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='indexer_offer'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.manga_id, 1 WHERE OLD.manga_id IS NOT NEW.manga_id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_indexer_offer_delete AFTER DELETE ON indexer_offer  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='indexer_offer'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_manga_author_insert AFTER INSERT ON manga_author  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='manga_author'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_manga_author_update AFTER UPDATE ON manga_author  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='manga_author'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.manga_id, 1 WHERE OLD.manga_id IS NOT NEW.manga_id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_manga_author_delete AFTER DELETE ON manga_author  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='manga_author'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_metadata_source_record_insert AFTER INSERT ON metadata_source_record  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='metadata_source_record'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_metadata_source_record_update AFTER UPDATE ON metadata_source_record  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='metadata_source_record'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.manga_id, 1 WHERE OLD.manga_id IS NOT NEW.manga_id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_metadata_source_record_delete AFTER DELETE ON metadata_source_record  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='metadata_source_record'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_manga_release_source_insert AFTER INSERT ON manga_release_source  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='manga_release_source'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_manga_release_source_update AFTER UPDATE ON manga_release_source  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='manga_release_source'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.manga_id, 1 WHERE OLD.manga_id IS NOT NEW.manga_id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_manga_release_source_delete AFTER DELETE ON manga_release_source  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='manga_release_source'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_wanted_attempt_insert AFTER INSERT ON wanted_attempt  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='wanted_attempt'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_wanted_attempt_update AFTER UPDATE ON wanted_attempt  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='wanted_attempt'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (NEW.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1; INSERT INTO read_model_series_revision(manga_id,revision) SELECT OLD.manga_id, 1 WHERE OLD.manga_id IS NOT NEW.manga_id ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_wanted_attempt_delete AFTER DELETE ON wanted_attempt  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='wanted_attempt'; INSERT INTO read_model_series_revision(manga_id,revision) VALUES (OLD.manga_id, 1) ON CONFLICT(manga_id) DO UPDATE SET revision=revision+1;  END;
CREATE TRIGGER read_model_author_insert AFTER INSERT ON author  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='author';  END;
CREATE TRIGGER read_model_author_update AFTER UPDATE ON author  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='author';  END;
CREATE TRIGGER read_model_author_delete AFTER DELETE ON author  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='author';  END;
CREATE TRIGGER read_model_release_block_insert AFTER INSERT ON release_block  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='release_block';  END;
CREATE TRIGGER read_model_release_block_update AFTER UPDATE ON release_block  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='release_block';  END;
CREATE TRIGGER read_model_release_block_delete AFTER DELETE ON release_block  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='release_block';  END;
CREATE TRIGGER read_model_download_job_insert AFTER INSERT ON download_job WHEN NEW.status IN ('queued','running','downloading','packaging','importing') BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='download_job';  END;
CREATE TRIGGER read_model_download_job_update AFTER UPDATE ON download_job WHEN (OLD.status IN ('queued','running','downloading','packaging','importing') OR NEW.status IN ('queued','running','downloading','packaging','importing')) AND (OLD.status IS NOT NEW.status OR OLD.chapter_id IS NOT NEW.chapter_id OR OLD.manga_id IS NOT NEW.manga_id) BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='download_job';  END;
CREATE TRIGGER read_model_download_job_delete AFTER DELETE ON download_job WHEN OLD.status IN ('queued','running','downloading','packaging','importing') BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='download_job';  END;
CREATE TRIGGER read_model_source_health_insert AFTER INSERT ON source_health  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='source_health';  END;
CREATE TRIGGER read_model_source_health_update AFTER UPDATE ON source_health  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='source_health';  END;
CREATE TRIGGER read_model_source_health_delete AFTER DELETE ON source_health  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='source_health';  END;
CREATE TRIGGER read_model_source_failure_insert AFTER INSERT ON source_failure  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='source_failure';  END;
CREATE TRIGGER read_model_source_failure_update AFTER UPDATE ON source_failure  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='source_failure';  END;
CREATE TRIGGER read_model_source_failure_delete AFTER DELETE ON source_failure  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='source_failure';  END;
CREATE TRIGGER system_status_manga_manga_insert AFTER INSERT ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:manga'; END;
CREATE TRIGGER system_status_manga_manga_update AFTER UPDATE ON manga WHEN OLD.monitored IS NOT NEW.monitored BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:manga'; END;
CREATE TRIGGER system_status_manga_manga_delete AFTER DELETE ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:manga'; END;
CREATE TRIGGER system_status_chapters_manga_insert AFTER INSERT ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:chapters'; END;
CREATE TRIGGER system_status_chapters_manga_update AFTER UPDATE ON manga WHEN OLD.id IS NOT NEW.id OR OLD.preferred_language IS NOT NEW.preferred_language BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:chapters'; END;
CREATE TRIGGER system_status_chapters_manga_delete AFTER DELETE ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:chapters'; END;
CREATE TRIGGER system_status_chapters_chapter_release_insert AFTER INSERT ON chapter_release  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:chapters'; END;
CREATE TRIGGER system_status_chapters_chapter_release_update AFTER UPDATE ON chapter_release WHEN OLD.id IS NOT NEW.id OR OLD.manga_id IS NOT NEW.manga_id OR OLD.language IS NOT NEW.language OR OLD.volume IS NOT NEW.volume OR OLD.chapter IS NOT NEW.chapter OR OLD.downloaded IS NOT NEW.downloaded BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:chapters'; END;
CREATE TRIGGER system_status_chapters_chapter_release_delete AFTER DELETE ON chapter_release  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:chapters'; END;
CREATE TRIGGER system_status_jobs_download_job_insert AFTER INSERT ON download_job  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:jobs'; END;
CREATE TRIGGER system_status_jobs_download_job_update AFTER UPDATE ON download_job WHEN OLD.status IS NOT NEW.status BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:jobs'; END;
CREATE TRIGGER system_status_jobs_download_job_delete AFTER DELETE ON download_job  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:jobs'; END;
CREATE TRIGGER system_status_coverage_manga_insert AFTER INSERT ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_manga_delete AFTER DELETE ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_series_metadata_insert AFTER INSERT ON series_metadata  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_series_metadata_update AFTER UPDATE ON series_metadata WHEN OLD.artwork_path IS NOT NEW.artwork_path OR OLD.last_synced_at IS NOT NEW.last_synced_at OR OLD.last_error IS NOT NEW.last_error BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_series_metadata_delete AFTER DELETE ON series_metadata  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_source_record_insert AFTER INSERT ON metadata_source_record  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_source_record_update AFTER UPDATE ON metadata_source_record WHEN OLD.manga_id IS NOT NEW.manga_id OR OLD.entity_key IS NOT NEW.entity_key OR OLD.entity_type IS NOT NEW.entity_type OR OLD.source IS NOT NEW.source BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_source_record_delete AFTER DELETE ON metadata_source_record  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_provider_correlation_insert AFTER INSERT ON metadata_provider_correlation  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_provider_correlation_update AFTER UPDATE ON metadata_provider_correlation WHEN OLD.manga_id IS NOT NEW.manga_id BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_provider_correlation_delete AFTER DELETE ON metadata_provider_correlation  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_manual_correlation_insert AFTER INSERT ON metadata_manual_correlation  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_manual_correlation_update AFTER UPDATE ON metadata_manual_correlation WHEN OLD.manga_id IS NOT NEW.manga_id BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_manual_correlation_delete AFTER DELETE ON metadata_manual_correlation  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_volume_metadata_insert AFTER INSERT ON volume_metadata  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_volume_metadata_update AFTER UPDATE ON volume_metadata WHEN OLD.manga_id IS NOT NEW.manga_id OR OLD.volume_key IS NOT NEW.volume_key OR OLD.artwork_path IS NOT NEW.artwork_path BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_volume_metadata_delete AFTER DELETE ON volume_metadata  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_chapter_release_insert AFTER INSERT ON chapter_release  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_chapter_release_update AFTER UPDATE ON chapter_release WHEN OLD.manga_id IS NOT NEW.manga_id OR OLD.volume IS NOT NEW.volume OR OLD.release_unit IS NOT NEW.release_unit OR OLD.chapter IS NOT NEW.chapter BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_chapter_release_delete AFTER DELETE ON chapter_release  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_sync_state_insert AFTER INSERT ON metadata_sync_state  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_sync_state_update AFTER UPDATE ON metadata_sync_state WHEN OLD.last_error IS NOT NEW.last_error BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_coverage_metadata_sync_state_delete AFTER DELETE ON metadata_sync_state  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:coverage'; END;
CREATE TRIGGER system_status_alert_rows_manga_insert AFTER INSERT ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:alert_rows'; END;
CREATE TRIGGER system_status_alert_rows_manga_update AFTER UPDATE ON manga WHEN OLD.id IS NOT NEW.id OR OLD.title IS NOT NEW.title OR OLD.title_override IS NOT NEW.title_override OR OLD.metadata_title IS NOT NEW.metadata_title OR OLD.preferred_language IS NOT NEW.preferred_language OR OLD.provider IS NOT NEW.provider OR OLD.primary_source_error IS NOT NEW.primary_source_error OR OLD.primary_source_error_since IS NOT NEW.primary_source_error_since BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:alert_rows'; END;
CREATE TRIGGER system_status_alert_rows_manga_delete AFTER DELETE ON manga  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:alert_rows'; END;
CREATE TRIGGER system_status_release_sources_manga_release_source_insert AFTER INSERT ON manga_release_source  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:release_sources'; END;
CREATE TRIGGER system_status_release_sources_manga_release_source_update AFTER UPDATE ON manga_release_source  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:release_sources'; END;
CREATE TRIGGER system_status_release_sources_manga_release_source_delete AFTER DELETE ON manga_release_source  BEGIN UPDATE read_model_revision SET revision=revision+1 WHERE table_name='status:release_sources'; END;
DELETE FROM "sqlite_sequence";
COMMIT;
PRAGMA user_version=16;
