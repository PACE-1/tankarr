# Code map: tankarr/database.py

Matches `fec3f23` (10,845 lines). Line references without a file name are in `tankarr/database.py`.

## 1. Purpose

`Database` owns the main SQLite schema, start-up migrations, the connection pool, and nearly all SQL for series, releases, download queues, metadata, authors and deletion receipts. It also holds two pieces of decision logic: which release to acquire (`_preferred_missing_releases`) and how releases are numbered (`_reconcile_numbering_connection`).

It does not belong here: network calls, file moves or hashing, HTTP responses, and login sessions (`tankarr/auth.py` keeps those in a separate database). New selection policy belongs in modules such as `series_unit.py`, `source_ranking.py` and `volume_policy.py`.

### Parts in their own modules

`Database` stays the one class that callers use. It inherits its parts, so every method keeps its name. The parts import shared helpers from `database_common.py`, never from `database.py`. The regions and line numbers below are those of `fec3f23`, before the split.

| Module | Class | Holds |
| --- | --- | --- |
| `database_schema.py` | `DatabaseSchema` | `SCHEMA`, `SCHEMA_VERSION`, `initialize` and the start-up migrations and repairs |
| `database_connection.py` | `DatabaseConnections` | The connection pool, `connect`, `read_snapshot` and `write_snapshot` |
| `database_authors.py` | `AuthorStore` | Authors, aliases, works, merges, series-to-author links |
| `database_import_lists.py` | `ImportListStore` | The ledger of import list entries |
| `database_common.py` | | `utc_now`, `ADOPTED_PROVIDER` and text helpers |

## 2. Regions

| Lines | Main names | What it does |
| --- | --- | --- |
| 1-68 | imports, `ADOPTED_PROVIDER`, `AdoptedFileProtected` | Dependencies; marker for books read in place |
| 69-721 | `SCHEMA` | Tables and most indexes, applied at every start |
| 722-811 | `QUEUE_CTE`, `QUEUE_ORDER`, `JOB_SELECT`, `TORRENT_SELECT`, status tuples | Shared SQL and the job/torrent states |
| 812-1009 | error classes, `utc_now`, `local_*_identity`, `logical_chapter_coverage` | Errors, stable local ids, chapter counting |
| 1010-1146 | `SCHEMA_VERSION`, `Database.__init__`, `_open`, `connect`, `read_snapshot`, `write_snapshot` | Pool and transactions |
| 1147-1627 | `initialize` | Backup, schema, columns, repairs, triggers, version |
| 1628-1749 | `_retire_direct_providers`, `_merge_provider_metadata_correlations` | Conversion of removed providers; declared identities |
| 1750-2203 | `upsert_manga`, `list_manga`, totals, `list_monitor_candidates`, `*_revision`, `get_manga` | Series writes, lists and cache fingerprints |
| 2204-2494 | `update_manga`, `set_manga_*`, `set_future_monitoring_capability` | Validated operator and metadata changes |
| 2495-2743 | `upsert_chapters` | Merge a source's release list |
| 2744-3132 | `replace_numbering_overrides`, `_reconcile_numbering_connection`, `shadow_numbering` | Canonical numbering |
| 3133-3477 | `upsert_release_source`, `forget_*`, `retire_*`, rejections | Source mappings and removal of stale offers |
| 3478-3523 | `adopt_catalogue_identity`, `set_release_pages` | Local series to catalogue work; page counts |
| 3524-3601 | reader bookmark and preference methods | One reading position and view per user and series; see [Users and access](access.md) |
| 3602-3862 | source lists, `record_*_source_result`, publication pause | Source check results and pause state |
| 3863-3929 | `configure_monitor_mode`, `list_monitored_manga` | Series-wide monitoring |
| 3930-4684 | `preferred_*`, `wanted_inputs`, `_preferred_missing_releases` | Wanted inputs and release selection |
| 4685-4870 | chapter monitoring, search cadence, volume overrides | Monitoring decisions below series level |
| 4871-4919 | setting overrides | Key/value settings |
| 4920-5144 | metadata records and correlations, `catalogue_identity_owners`, `get_setting` | External identities |
| 5145-5265 | `touch_suwayomi_manga`, `suwayomi_catalogue_keep_ids` | Ids protected from catalogue cleanup |
| 5266-5886 | author methods, `merge_authors` | Authors, aliases, works, merges |
| 5887-6410 | series/volume metadata, artwork, sync state | Resolved metadata and covers |
| 6411-6433 | `record_monitor_result` | Result of a monitor check |
| 6434-6671 | `list_*chapters`, `get_chapter`, path lists | Release reads of different widths |
| 6672-6885 | `assert_*_deletion_ready`, deletion operations, `delete_unused_local_series` | Deletion checks and receipts |
| 6886-7157 | `delete_manga_record`, `reset_*_file(s)` | Remove a series or its file ownership |
| 7158-7638 | `mark_chapter_downloaded`, `publish_*_chapter`, `relocate_chapter_library_file` | Library file ledger |
| 7639-8112 | `create_job`, `claim_queued_job`, `list_jobs`, `retry_job` | Download jobs |
| 8113-8267 | `reclassify_*`, `set_release_book` | Turn chapter rows into books |
| 8268-8362 | match reviews | History of near matches |
| 8363-8491 | `record_wanted_attempt`, `forget_*` | Answers from recovery channels |
| 8492-8687 | page quality, page signatures, content alignment | File measurements |
| 8688-8786 | indexer offers, `pending_book_volumes` | Books offered or arriving |
| 8787-8907 | reclassification repair, `replace_chapter_map`, `chapter_map` | Chapter-to-volume map |
| 8908-9041 | demotion constants, dismissed alerts, import list ledger | Small ledgers |
| 9042-9309 | source failures and health, `block_release` | Source ranking evidence; blocked releases |
| 9310-9349 | `slot_release_ids`, `_download_slot_release_ids` | Alternatives for one slot |
| 9350-9688 | cancel, prune, retarget, `list_queued_job_heads` | Queue upkeep and order |
| 9689-9764 | `record_source_circuit`, `update_job` | Source cooldown; job progress |
| 9765-10263 | torrent downloads, ledger, blocklist | External client downloads |
| 10264-10379 | `_commit_deletion_operation`, `_require_*`, `_raise_for_active_*`, logical counts | Shared guards |
| 10380-10641 | `_decode_*`, slot keys, `_volume_coverage` | Row decoding |
| 10642-10797 | `_ensure_column`, start-up repairs, `unobtainable_indexer_volumes`, `_migrate_download_job_table` | Migration helpers, plus one ordinary query |
| 10798-10845 | `_decode_chapter`, `_decode_job` | Row decoding |

## 3. Main flows

**Start-up**
1. `refuse_newer_schema` stops the start before any write if the schema version is higher than `SCHEMA_VERSION`. The app then calls `initialize` (`tankarr/app.py:548`). An older existing database is backed up first (`:1155`).
2. `SCHEMA` runs (`:1165`), then missing columns and repairs.
3. Interrupted jobs return to `queued` (`:1522`); interrupted torrent imports too (`:1526`).
4. Numbering runs for changed series (`:1533`).
5. Cache triggers are installed (`:1624`) and the version is written last (`:1626`).

**Source refresh**
1. `upsert_chapters` rejects ids owned by another series (`:2514`).
2. It writes changed rows only (`:2663`).
3. If a row was written, `_reconcile_numbering_connection` recomputes the series in the same transaction (`:2741`).

**Choose a release**
1. `_preferred_missing_releases` drops unresolved, unfetchable and out-of-range releases (`:4253`).
2. `select_releases` picks chapters or volumes (`:4356`).
3. Ownership, active jobs and overrides close slots (`:4573`).
4. Blocks and `source_ranking.best` choose one release per slot (`:4612`).
5. The service applies more gates before `create_job` (`tankarr/service.py:2984`).

**Download job**
1. `create_job` checks policy, numbering and blocks, then queues (`:7663`).
2. `list_queued_job_heads` offers one job per series (`:9623`).
3. `claim_queued_job` repeats the gates under a write lock (`:7809`).
4. `update_job` records progress (`:9723`). `mark_chapter_downloaded` records the file and drops queued alternatives (`:7159`).

**Delete a series**
1. `delete_manga_record` takes the write lock and refuses active work (`:6897`).
2. It can store a file-cleanup request (`:6930`).
3. It deletes jobs explicitly, then the series; foreign keys remove the rest (`:6941`).
4. `finish_series_deletion` commits the receipt and closes the request (`:6955`).

## 4. State and locks

- **Pool:** up to eight idle connections, guarded by `_pool_lock` (`:1022`, `:1060`). More can be open at once. WAL mode, foreign keys on, 30 s busy timeout.
- **Snapshots:** `_read_snapshot` is thread-local. Within a snapshot, every `connect()` returns that same connection (`:1090`). `service.py` inspects this attribute directly (`:846`, `:1321` there).
- **Caches:** `_health_cache` lasts 30 s (`:9211`); `_catalogue_owners` is keyed by row counts and highest row ids (`:5094`).
- **Runtime policy:** `app.py` sets `source_ranking`, `provider_priority`, `enforce_complete_volumes` and `deprioritised_sources`. `operations.py` copies them to a temporary instance.
- **Read-model clocks:** triggers from `library_snapshot.py` and `status_snapshot.py` update `read_model_revision` and `read_model_series_revision`.
- **Background tasks:** none. The service's asyncio mutation lock is outside this class.

## 5. Rules that must hold

| Rule | Enforced at | Test |
| --- | --- | --- |
| One active job per release | Unique partial index `:1515` | `test_database.py::test_prune_duplicate_queued_jobs_keeps_one_job_per_chapter` covers slot pruning; no direct index test found |
| A blocked release is not queued automatically | `:7717` | `test_database.py::test_a_blocked_release_is_never_queued_automatically` |
| Policy is checked again at claim | `:7851` | `test_complete_volumes_only.py::test_queued_chapter_job_never_starts_once_the_policy_is_on` |
| A source entry serves one series | `:3160`; code check, not a unique constraint | `test_database.py::test_one_source_entry_cannot_serve_two_series` |
| A refresh never turns a book back into a chapter | `:2602` | `test_database.py::test_a_release_can_be_upgraded_to_a_book_but_not_downgraded` |
| Adopted books are not managed files | `:7117`, `:7175` | `test_readonly_libraries.py` |
| File reset clears path, hashes, jobs and wanted answers together | `:6972-7157` | `test_deletion.py::test_delete_chapter_file_clears_the_imported_content_ledger` covers the hash |
| Unfinished torrents block series removal | `:10338` | `test_series_deletion_queue.py::test_unfinished_download_remains_protected` |
| Clocks commit or roll back with the data | triggers | `test_backend_readmodels.py::test_revision_clocks_are_transactional_and_observe_other_connections` |

## 6. Traps

- Nested `connect()` calls use **different** connections outside a snapshot. A nested write while the outer block is writing waits on its own lock. Use `write_snapshot`.
- `reset_chapter_files` with a bookmark target calls other methods (`:7034`). Its callers must open `write_snapshot` first, as both do now.
- Methods that write also work inside `read_snapshot`, and commit when it ends. Nothing prevents this.
- `SCHEMA` runs before `_ensure_column`. An index on a newly added column of an existing table must be created later, as at `:1511`.
- `_decode_chapter` replaces `chapter` with the canonical number, or `None` for books and unmapped releases (`:10816`). Raw SQL sees the stored column.
- `ACTIVE_DOWNLOAD_STATUSES` excludes `queued`; `ACTIVE_TORRENT_STATUSES` includes `completed` and `review`.
- `pending_book_volumes([])` returns every series; `list_manga([])` returns none.
- `suwayomi_catalogue_keep_ids` also deletes expired rows (`:5257`).
- `app.py` reads `manga_revision` fields **by position** (1, 7 and 9). Append new fields after the last one.
- `release_block` holds source releases by id; `release_blocklist` holds torrent and usenet releases by hash or title.
- `release_block.expires_at` is empty for a lasting block. `expire_release_blocks` drops the others at the next automatic pass.
- `torrent_failure_retryable` decides whether a failed `torrent_download` still hides its release. A row without a `failure_scope` always does.
- `_clear_blocks_without_release_fault` runs once, when a database older than version 16 is opened.
- `merge_authors` copies aliases and works; the merged author keeps its own rows.
- `download_job` has no foreign keys, so deleting a release does not delete its jobs.
- The numbering fingerprint hashes the values numbering reads, not `updated_at`. A column that `_reconcile_numbering_connection` starts to read must be added to `_numbering_fingerprint_connection`, or a start-up skips a real change.

## 7. Where to add roadmap features

None of these features has a table here today.

| Feature | Hook |
| --- | --- |
| Any new table | In `database_schema.py`: add to `SCHEMA`, raise `SCHEMA_VERSION`, put data changes in `initialize` before `install_slot_history`. Put its queries in a new store module that uses `connect()` |
| Requests | Done: `title_request`, see [Requests](requests.md) |
| Release tracking per language | `chapter_release.language` exists, but `manga` has one `preferred_language`. Add a series/language table, then change `_preferred_missing_releases` (`:4237`), `wanted_inputs` (`:4012`), the count joins (`:1891`, `:2189`, `:3917`, `:6295`) and `library_snapshot.py:196` |
| Feed sync | Store feed cursors in a new table and send results through `upsert_chapters` (`:2496`) or the indexer path, so ownership and numbering checks still run |
| Quality profiles | Profile table plus a nullable reference on `manga`, allowed in `update_manga` (`:2215`). Apply it where `source_ranking.best` is called (`:4385`, `:4636`, `:4657`) and in the job gates. `page_quality` measures files; it is not a profile |
| Discovery | Cache outside `manga`. Mark owned works with `catalogue_identity_owners` (`:5094`). `mangabaka_work` already caches author works |

If Library or Wanted shows the new data, add its table to the revision lists in `library_snapshot.py:18-37`.

## 8. Moving another part

One area per pull request, without changing any statement:

- Move whole methods into a class in a new `database_<area>.py` and add the class to the bases of `Database`. Callers do not change.
- A module-level helper that both sides use goes to `database_common.py`.
- The table stays in `SCHEMA`.
- A test that replaces a module-level name, such as `tankarr.database.utc_now`, must name the module where the method now lives.

## 9. SQL tables

Owner is the module that writes the table in normal use; "database" means this file. Names are methods here unless a module is given. "Cascade" means rows also disappear with their parent. Main readers are listed, not every one.

### Series, releases and numbering

| Table | Owner | Purpose | Writers | Readers |
| --- | --- | --- | --- | --- |
| `manga` | database | Series, overrides, monitoring | `upsert_manga`, `update_manga`, `set_manga_*`, `set_manual_metadata`, `configure_monitor_mode`, `record_*_result`, `adopt_catalogue_identity`, `delete_manga_record`, `delete_unused_local_series` | Almost all; library snapshot, metrics, read-only libraries |
| `chapter_release` | database, read-only libraries | Every known release and its library file | `upsert_chapters`, numbering, `publish_*`, `mark_chapter_downloaded`, `relocate_*`, `reset_*`, `reclassify_*`, `forget_*`, `retire_*`; `readonly_libraries`; cascade | Almost all; library snapshot, reader scan, audits, metrics |
| `manga_release_source` | database | Source entries linked to a series | `upsert_release_source`, `record_release_source_result`, `note_release_source_attempt`, `delete_release_source`, `retire_*`; cascade | `list_release_sources`, monitor candidates |
| `release_source_rejection` | database | Source entries not to link again | `add_`/`clear_release_source_rejection`; cascade | `release_source_rejections` |
| `series_chapter_map` | database | Chapter-to-volume claims by source | `replace_chapter_map`; cascade | `chapter_map`, `wanted_inputs`, numbering, library snapshot |
| `release_numbering_override` | database | Reviewed number corrections | `replace_numbering_overrides` (no caller found in the application); cascade | Numbering |
| `numbering_reconciliation` | database | Last numbering fingerprint | `_reconcile_all_numbering_connection`; cascade | Same method |
| `publication_pause` | database | Hiatus state | `record_publication_pause`; cascade | `publication_pause`, `manga_revision` |

### Wanted and source evidence

| Table | Owner | Purpose | Writers | Readers |
| --- | --- | --- | --- | --- |
| `volume_monitor_override` | database | Per-volume monitored/ignored | `set_volume_monitor_override`; cascade | `list_volume_monitor_overrides`, `wanted_inputs`, library snapshot |
| `wanted_attempt` | database | Latest answer per slot and channel | `record_wanted_attempt`, `forget_indexer_answers`, `forget_wanted_attempts`, file resets; cascade | `wanted_attempts`, `wanted_inputs`, `unobtainable_indexer_volumes`, library snapshot |
| `wanted_search_state` | database | Search schedule per series | `save_`/`reset_wanted_search_state`, file resets; cascade | `wanted_search_states` |
| `indexer_offer` | database | Books seen on indexers | `record_`/`delete_indexer_offers`; cascade | `list_indexer_*`, `wanted_inputs`, library snapshot |
| `match_review` | database | Near-match history | `add_`/`resolve_match_review`; cascade | `list_match_reviews`, Suwayomi keep ids |
| `release_block` | database | Failed source releases | `block_release`, `unblock_release`, `retry_job`, start-up repairs; cascade | `blocked_releases`, `create_job`, `wanted_inputs` |
| `source_failure` | database | Failures per series and source | `record_source_failure`, `clear_source_failures`; cascade | `demoted_sources`, `wanted_inputs` |
| `source_health` | database | Global source score | `_record_source_health_connection` | `source_health_rows`, `wanted_inputs` |
| `source_circuit` | database | Source cooldown | `record_source_circuit` | `claim_queued_job`, `list_queued_job_heads`, `JOB_SELECT`, `source_retry_at` |
| `suwayomi_catalogue_touch` | database | Recently viewed catalogue ids | `touch_suwayomi_manga`, `suwayomi_catalogue_keep_ids` | `suwayomi_catalogue_keep_ids` |

### Jobs, downloads and deletion

| Table | Owner | Purpose | Writers | Readers |
| --- | --- | --- | --- | --- |
| `download_job` | database | Direct download queue and history | `create_job`, `claim_queued_job`, `update_job`, `annotate_job`, `retry_job`, cancel/prune/retarget, relocation and resets; backup restore | Job lists, Wanted, path lists, maintenance, assembly, metrics |
| `torrent_download` | database | Torrent, usenet and direct-file downloads | `create_`/`update_`/`retry_`/`delete_torrent_download`, `set_torrent_download_protocol`; backup restore; cascade | Torrent lists, `pending_book_volumes`, deletion guard, maintenance, assembly, torrents |
| `torrent_ledger` | database | Hashes ever handed to a client | `create_torrent_download`, `initialize` | `torrent_hashes_added_by_tankarr` |
| `release_blocklist` | database | Failed external releases | `block_failed_release`, `_clear_release_blocks` | `failed_release_blocks`, `list_release_blocklist` |
| `deletion_operation` | database | Receipt linking file moves to database changes | `create_`/`delete_deletion_operation`, `mark_deletion_replacement`, `_commit_deletion_operation`, `record_deletion_reconciliation_failure` | `get_`/`list_deletion_operations` |
| `series_deletion_request` | database | File cleanup after series removal | `delete_manga_record`, `retry_`/`finish_series_deletion` | `pending_series_deletions` |

### Files and reading

| Table | Owner | Purpose | Writers | Readers |
| --- | --- | --- | --- | --- |
| `page_quality` | database | Page measurements per chapter | `record_`/`forget_page_quality`, start-up repair; cascade | `page_quality`, `manga_revision` |
| `book_page_signatures` | database | Page signatures by file hash | `record_book_page_signatures` | `book_page_signatures` |
| `chapter_content_alignment` | database | Whether chapter pages occur in a book | `record_content_alignment`; cascade | `content_alignment` |
| `user_account` | `users.py` | Accounts, password hashes, session stamps | `UserStore`; first administrator at start-up | `UserStore` |
| `anilist_account`, `anilist_progress` | `anilist_progress.py` | Connected AniList accounts, updates to send | `AniListProgress`; cascade | `AniListProgress` |
| `api_key` | `users.py` | Limited keys: user, name, scopes, digest | `ApiKeyStore`; cascade | `ApiKeyStore` |
| `title_request` | `requests.py` | Who asked for which title, and the answer | `RequestStore` | `Requests` |
| `series_setup` | `catalogue_add.py` | Added series whose first search did not finish | `CatalogueAdds` | start-up |
| `reader_bookmark` | database | Reading position per user | `save_`/`clear_reader_bookmark`; cascade | `reader_bookmark`, `list_reader_bookmarks` |
| `reader_preference` | database | Reading view per user and series | `save_reader_preference`; cascade | `reader_preference` |
| `library_root` | `library_roots.py` | Additional library folders; `manga.library_root_id` names the one of a series, NULL is the main library | `add`, `update`, `remove` | Same module |
| `library_move` | `library_move.py` | Journal of a series that is moved to another folder; the row is deleted when it is done | `request`, `_run` | Same module |
| `readonly_library_root` | `readonly_libraries.py` | Folders read in place | `add_root`, `remove_root` | Same module |
| `adopted_file` | `readonly_libraries.py` | Location of an adopted book | `_register_group`, `remove_root`; cascade | Same module |
| `reader_binding` | `readers.py` | External reader identity cache, created on demand | `_kavita_binding` | Same function |

### Metadata and authors

| Table | Owner | Purpose | Writers | Readers |
| --- | --- | --- | --- | --- |
| `metadata_source_record` | database | Matched record per source | `save_`/`delete_metadata_source_record(s)`; cascade | Record lists, `publication_signals`, `catalogue_identity_owners`, library snapshot |
| `published_work` | `published_works.py` | Dated editions per language, edition and medium | `replace_works`, `add_upcoming_works`; cascade | `list_works`, `released_volume_count` |
| `release_slot` | `release_slots.py` | One row per volume or chapter, language and edition, with its date and date source | `sync_slots`; cascade | `list_slots`, `refresh_volume_releases`, `release_calendar.calendar_entries` |
| `published_work_check` | `published_works.py` | When a series' editions were last read, and for which catalogue id | `replace_works`; cascade | `works_due`, `series_without_works`, `add_upcoming_works` |
| `metadata_manual_correlation` | database | Operator-pinned external ids | `replace_manual_metadata_correlations`; cascade | Correlation list, `metadata_overview` |
| `metadata_provider_correlation` | database | Ids declared by the origin provider | `_merge_provider_metadata_correlations`; cascade | Correlation list, `metadata_overview` |
| `series_metadata` | database | Resolved series metadata and cover | `save_series_metadata`, `record_series_metadata_error`, `mark_series_metadata_synced`, `record_series_sync_error`; cascade | `get_series_metadata`, Wanted, numbering, job lists, library snapshot |
| `volume_metadata` | database | Metadata and cover per volume | `save_volume_metadata`; cascade | `list_volume_metadata`, `metadata_overview`, cover audit |
| `series_artwork_candidate` | database | Available covers | `replace_`/`upsert_series_artwork_candidate(s)`; cascade | `list_series_artwork_candidates` |
| `series_artwork_preference` | database | Chosen cover | `set_series_artwork_preference`; cascade | `get_series_artwork_preference` |
| `metadata_sync_state` | database | Last data sent to a reader | `record_metadata_sync_state` | `get_metadata_sync_state`, `metadata_overview` |
| `author` | database | Author and refresh state | `create_author`, display-name and refresh methods, `merge_authors` | Author reads, library snapshot |
| `author_alias` | database | Names of an author | `add_author_alias`, `merge_authors`; cascade | `find_authors_by_alias`, author reads |
| `author_work` | database | Author-to-work links | `seed_author_work`, `replace_author_works`, `merge_authors`; cascade | Author reads |
| `mangabaka_work` | database | Cached catalogue works | `seed_author_work`, `replace_author_works` | `_decode_author_row` |
| `manga_author` | database | Series-to-author links | `replace_manga_authors`, `merge_authors`; cascade | Author lists, library snapshot |
| `author_merge` | database | Merge history | `merge_authors` | `_decode_author_row` |

### Application state

| Table | Owner | Purpose | Writers | Readers |
| --- | --- | --- | --- | --- |
| `setting` | database | Settings and internal markers | `save_setting`, `apply_setting_changes`, `delete_setting`, start-up repair; backup restore | `get_setting`, `get_setting_overrides`, maintenance, backups |
| `dismissed_alert` | database | Hidden alerts and their signature | `dismiss_alert` | `dismissed_alerts` |
| `import_list_item` | database | Handled entries per list account | `record_import_list_item`, `requeue_import_list_items` | `import_list_items` |
| `translation_discovery` | `translation_store.py` | Discovery cursor | `discovery_batch`; cascade | Same module, `delete_unused_local_series` |
| `translation_job` | `translation_store.py` | Translation queue | `create`, `update`; cascade | Same module, `delete_unused_local_series` |
| `read_model_revision` | `library_snapshot.py`, `status_snapshot.py` | Change counters per table or status section | Triggers | `_read_model_revision`, library and status snapshots |
| `read_model_series_revision` | `library_snapshot.py` | Change counter per series | Triggers | `library_snapshot.manga_revisions` |
