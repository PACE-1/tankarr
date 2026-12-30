# tankarr/service.py (9,444 lines, at fec3f23)

Paths are relative to the repository root. `S:123` means `tankarr/service.py:123` and `DB:123` means `tankarr/database.py:123`.

## 1. Purpose

`TankarrService` is the single owner of changes that touch both the database and the library folder: adding series, choosing releases, running downloads, publishing, replacing, renaming and deleting files, and telling the reader server about it. Almost every such change runs under one lock.

It does not own SQL and release selection (`database.py`), ranking rules (`source_ranking.py`), scheduling (`monitor.py`, `worker.py`, `maintenance.py`, `app.py`), source protocols (`providers/`), metadata matching (`metadata/`) or archive building (`archive.py`). Do not add those here.

### Parts in their own modules

`TankarrService` stays the one class that callers use. It inherits its parts, so every method keeps its name, and the state stays in `TankarrService.__init__`. The parts import shared errors, records and constants from `service_common.py`, never from `service.py`. Move one area per pull request, without changing a statement. A test that replaces a module-level name, such as `tankarr.service.install_atomically`, must name the module where the method now lives. The regions and line numbers below are those of `fec3f23`, before the split.

| Module | Class | Holds |
|---|---|---|
| `service_paths.py` | `LibraryPaths` | Library roots, recorded paths, the shared-file guard, path checks, the library identity file |
| `service_journal.py` | `DeletionJournal` | Quarantine, commit, rollback and recovery of deletions; the recycle bin |
| `service_reader_sync.py` | `ReaderSync` | Scans, the full refresh, deletion receipts and trash of the reader server |
| `service_organizer.py` | `LibraryOrganizer` | Standard names, naming templates, duplicate copies, untracked files, empty folders |
| `service_wanted.py` | `WantedList` | `list_wanted` and its cache per series |
| `service_downloads.py` | `DownloadJobs` | `process_download_job`, publishing and recovery of a download, retries and local faults |
| `service_common.py` | | Errors, `FileQuarantine`, `LibraryRelocation`, constants |

## 2. Regions

| Lines | Main functions | What it does |
|---|---|---|
| 1-265 | imports, `_FileReferenceSnapshot`, exceptions | Error types used by API handlers; cached directory listing for one shared-path check |
| 266-399 | `FileQuarantine`, `LibraryRelocation`, `catalogue_future_monitoring`, `_wanted_*` | Constants, records and pure helpers |
| 400-508 | `__init__`, `provider_for`, `assert_mutations_allowed` | Locks, state, provider lookup, global "changes are blocked" gate |
| 509-753 | `add_manga`, `add_catalogue_series`, `add_manual_series`, `adopt_catalogue_identities` | Adding and previewing series |
| 754-1006 | `register_local_import_series`, `publish_local_import`, `_book_publication`, `_finish_import_thread` | Local import entry points; ledger and cover in one transaction |
| 1007-1457 | `_publish_external_import_locked`, `_replace_assembled_import_locked` | Publishing torrent, upload and translated books; replacing an assembled book |
| 1458-1750 | `_publish_local_import_locked`, `_validate_matching_local_import` | Local publication, content comparison, cover |
| 1751-2099 | `rename_manga`, `apply_metadata_title`, `_apply_series_title_state_locked` | Title change with file move and rollback |
| 2100-2245 | `refresh_manga`, `create_manual_download_job` | Source refresh; manual and replacement jobs |
| 2246-2915 | `_settle_degraded_download`, `audit_library_page_quality`, `recover_degraded_chapters` | Page quality gate, audit and repair |
| 2916-3197 | `apply_unit_strategy`, `create_missing_download_jobs`, `_volume_first_candidates`, `_rerank_queued_jobs_locked` | Choosing what to queue |
| 3198-3528 | `_reconcile_release_units`, `failover_failed_release` | Retry constants, chapter/book reclassification, next release after a failure |
| 3529-3907 | `list_wanted` | Wanted list with a per-series cache |
| 3908-4294 | `remove_release_source`, `delete_manga`, `enqueue_manga_deletion`, `process_series_deletions`, `delete_chapter_file` | Removing sources, series and single files |
| 4295-4648 | `align_chapter_contents`, `retire_redundant_chapter_files` | Proving that a book contains chapters, then retiring them |
| 4649-5219 | `delete_chapter_files`, `delete_volume_files`, `duplicate_chapter_files`, `_verify_upgrade` | Bulk deletion and duplicate removal |
| 5220-5384 | `_library_paths_for_chapters`, `_assert_library_paths_not_shared`, `_library_root` | Resolving recorded paths; ownership guard |
| 5385-5544 | `publish_metadata_to_library` | Rewriting ComicInfo and artwork sidecars |
| 5545-5674 | `refresh_komga_library` and status | Full reader refresh, merged when concurrent |
| 5675-6010 | `library_orphans`, `automatic_library_cleanup` | Untracked files, empty folders |
| 6011-6120 | `reconcile_komga_library`, `_purge_stale_komga_trash` | Comparing tracked files with the reader |
| 6121-6884 | `organize_library`, `_organize_library_files` | Moving every file to its standard name; resolving duplicates |
| 6885-7081 | `rename_library`, `_organize_with_naming`, `_organization_skip` | Naming templates, preview and apply, startup skip stamp |
| 7082-7405 | `_relocation_order`, `_commit_library_relocation`, `_organize_imported_chapter_locked` | One verified move; choice of duplicate keeper |
| 7406-7526 | `_validate_library_identity`, `_provision_library_identity` | Marker file proving this is the right library |
| 7527-7574 | `_confined_*` | Path checks |
| 7575-8397 | `_stage_library_files`, `_commit_file_quarantine`, `recover_file_quarantines`, `purge_recycle_bin` | Deletion journal, recovery, recycle bin |
| 8398-8724 | `_sync_imported_path_with_komga`, `_request_komga_reconciliation` | Reader sync and deletion receipts |
| 8725-8749 | `_logical_chapter_count`, `_latest_chapter` | Display helpers |
| 8750-8943 | `_publish_download_import_locked`, `_retire_superseded_download_locked` | Publishing a download; retiring the old file |
| 8944-9444 | `process_download_job`, `_complete_recovered_import` | Download job from claim to end |

## 3. Main flows

**A. Queue missing items**
1. `monitor.queue_missing` (`tankarr/monitor.py:2391`) calls `create_missing_download_jobs` (S:2984).
2. `apply_unit_strategy` (S:2916) settles chapters or volumes; `_rerank_queued_jobs_locked` (S:3142) retargets or cancels queued jobs.
3. `preferred_download_candidates` (DB:3931) gives one release per slot; `_volume_first_candidates` (S:3036) filters them.
4. Undownloadable, blocked and already covered releases are skipped. `create_job` (DB:7663) adds the rest.

**B. Run a download**
1. `process_download_job` (S:8949) plans a path and claims the job under the lock.
2. Without the lock: `download_pages`, `_assess_downloaded_pages` (S:2355), strip slicing if needed, `_settle_degraded_download` (S:2257), `package_cbz_validated`.
3. With the lock: `_publish_download_import_locked` (S:8750) installs the file, records it, retires the superseded file and applies the standard name.
4. Without the lock: reader sync, source health and quality records. The job is then completed and a notification sent.

**C. Delete a file** (`_delete_chapter_file_locked`, S:4266)
1. Resolve paths; check that nothing else owns them (S:5265); check jobs.
2. `_stage_library_files` (S:7575) writes a manifest, then moves files into a quarantine folder.
3. The database reset commits the operation in the same transaction.
4. `_commit_file_quarantine` (S:7856) finishes the files. On a database error, `_handle_deletion_database_exception` (S:7694) decides from the journal.
5. After releasing the lock, `_request_komga_reconciliation` (S:8534) drains the receipt.

**D. External import** (`publish_external_import`, S:1007)
1. Check language and identity; find an existing book with the same language, volume and chapter.
2. Reuse the file if its page content matches, otherwise install the staged archive.
3. Publish ledger and cover inside `_book_publication` (S:831). If that fails, a newly installed file is removed. Book assembly passes `revalidate`, which checks its plan again inside this transaction by file size and change time; all hashing happens before it.
4. Apply the standard name.

**E. Organize or rename**
1. `organize_library` (S:6121) or `rename_library` (S:6949) prepares the reader for moves.
2. `_organize_library_files` (S:6234) resolves duplicates, plans moves and orders them with `_relocation_order` (S:7083).
3. `_commit_library_relocation` (S:7116) checks the hash, moves without overwriting, updates the database, and moves back on error.

### Download job states

| From | To | Where and why |
|---|---|---|
| none | `queued` | `create_job` DB:7663. An active job for the same release is returned instead. A blocked release needs `force` |
| `queued` | `running` | `claim_queued_job` DB:7809, one transaction. Does nothing while a retry deadline or source cooldown is in the future |
| `queued` | deleted | At claim: no longer allowed, volumes-only policy, unresolved numbering, or another release of the slot is active (DB:7859-7910). Also re-ranking (S:3142) and `mark_chapter_downloaded` for the same slot (DB:7159) |
| `queued` | `failed` | Path cannot be verified or planned (S:9006, S:9025); `failure_scope` is `review` |
| `running` | `downloading` | Page progress (S:9086) |
| `downloading` | `packaging`, then `importing` | S:9156, S:9170 |
| `running` | `importing` | Planned file already exists and matches its stored hash (S:8878) |
| `importing` | `completed` | S:9214, or S:9395 after recovery |
| active | `queued` | Changes blocked (S:9230); local fault (see below); temporary source error, at most 3 times after 30, 60 and 120 s, pages kept (S:9277); restart (DB:1523) |
| active | `failed` | Everything else (S:9314). `failure_scope` is `service`, `release` or `review` |
| `failed` | `queued` | `retry_job` DB:8062; also removes the release block |
| `queued`, `running`, `downloading`, `packaging` | deleted | `DownloadWorker.remove`, then `cancel_job` DB:9361. Refused during `importing` |

After `failed`, the worker calls `failover_failed_release` (S:3447). A `release` failure blocks that release and queues the next one. A `service` failure only counts against the source. A `review` failure does neither: `create_job` refuses that release until an operator retries or forces it.

`failures.py` decides whose fault an exception is. A local fault that every download would meet (`pauses_downloads`: full disk, missing library, unusable database) requeues the job, and `note_local_fault` holds the worker and the torrent imports for 60 s, doubling to 15 minutes. An additional folder that is away or full (`blame_full_folder`) holds up only the series in it. Any other local fault, and any error after publishing, backs off through `next_retry_at` and becomes `review` at the fifth failure. The pause is kept in memory, so a restart retries at once.

## 4. State and locks

**Locks**

| Lock | Protects | Notes |
|---|---|---|
| `_mutation_lock` (S:418) | Every database plus library change | `asyncio.Lock`, not re-entrant |
| `_komga_reconciliation_lock` (S:419) | Draining deletion receipts | Only holder: `_request_komga_reconciliation` (S:8539). It takes `_mutation_lock` inside |
| `_komga_refresh_lock` (S:420) | Full reader refresh | Only holder: `refresh_komga_library` (S:5612) |
| `_wanted_series_cache_lock` (S:434) | Wanted cache | Thread lock; S:3607, S:3849, S:3861 |

**All `_mutation_lock` holders.** None awaits a source or the reader server while it holds the lock: fetch first, then lock, then read the row again and drop an answer that no longer fits it.

| Group | Holder (line of the `async with`) |
|---|---|
| Add series | `add_manga` 549, `add_catalogue_series` 588, `add_manual_series` 623, `register_local_import_series` 759 |
| Import | `publish_local_import` 869, `managed_local_import_probe` 935, `reuse_managed_local_import` 961, `publish_external_import` 1017 |
| Refresh and title | `refresh_metadata` 1752, `rename_manga` 1778, `apply_metadata_title` 1800, `refresh_manga` 2101 |
| Queue | `create_manual_download_job` 2191, `create_missing_download_jobs` 2989, `rerank_queued_jobs` 3194, `reconcile_persisted_explicit_chapters` 3399, `failover_failed_release` 3457 |
| Delete | `remove_release_source` 3918, `delete_manga` 3974, `process_series_deletions` 4054, `delete_chapter_file` 4253, `delete_chapter_files` 4659, `delete_volume_files` 4720, `delete_duplicate_chapter_files` 4966 |
| Library care | `publish_metadata_to_library` 5392, `delete_empty_library_folders` 5791, `recycle_library_orphans`, `automatic_library_cleanup`, `organize_library` 6136, `rename_library` 6961 |
| Recovery | `recover_file_quarantines` 8021, `purge_recycle_bin` 8309, `_reconcile_replacement_receipt` 8506 and 8524 |
| Download | `process_download_job` 8956 (claim), 9181 (publish), 9214 (complete), 9231 (pause), 9263 (fail or retry); `_complete_recovered_import` 9381 and 9395 |
| Other modules | `worker.py:209` `remove`; `audit_actions.py:261` `apply`; `operator_map.py:468` `change`; `translation.py:198` `_queue_sources`, `:964` `_publish`; `translation_routes.py:33` `retry`, `:50` `cancel`, `:113` `upload`; `translation_acquisition.py:366` `stage_torrent`; `verified_books.py:200` `change`; `chapter_recovery.py:95` `queue`; `assemble.py:697` `assemble`; `readonly_libraries.py:709` `adopt` |

**Memory state**

| Field | Used by |
|---|---|
| `last_deletion_recovery`, `last_library_organization` | Feed `assert_mutations_allowed`; startup code in `app.py` also writes the first |
| `last_komga_*` | Status pages; `app.py` startup writes `last_komga_library_alignment` |
| `_wanted_series_cache` | `list_wanted` only |
| `_orphan_summary` | Kept 600 s; cleared by organize and orphan removal |
| `_naming_override` | Set only during `_organize_with_naming` |
| `import_artwork`, `_komga_refresh_post_scan` | Hooks installed at `tankarr/app.py:648-649` |

Tables changed through `Database`: mainly `chapter_release`, `download_job`, `deletion_operation`, `release_block`, `source_failure`, `source_health`, `source_circuit`, `page_quality`, `setting` and the series tables. `monitor.py`, `worker.py` and `metadata/` also write some of them.

The service starts no permanent task. `DownloadWorker`, the monitor, `maintenance.py` and `library_maintenance_loop` (`tankarr/app.py:2106`) call it.

## 5. Rules that must hold

| Rule | Enforced at | Test |
|---|---|---|
| A replaced download is hash-checked and moved to the recycle bin | `_retire_superseded_download_locked` | `test_download_replacement.py` |
| The new file is published before the old one is retired | S:8765-8769 | `test_download_replacement.py:37`, `:69` |
| The manifest is durable before the first move | S:7614 | `test_deletion.py:958`, `:1003` |
| After a database commit, files are never rolled back | S:7694 | `test_deletion.py:1136` |
| A path owned by another release or job is never deleted | S:5265 | `test_deletion.py:780`, `:802`, `:827` |
| A move never overwrites a file | S:7116 | `test_organization.py:393` |
| A failed database update moves the file back | S:7141-7154 | `test_organization.py:449` |
| The lock is kept until file work ends, even if the request is cancelled | `_finish_import_thread` S:994 | `test_deletion.py:175`, `test_series_unit_actions.py:116`, `test_responsiveness.py` |
| An existing planned file is adopted only if its hash matches | S:9340 | `test_deletion.py:1616`, `:1679` |
| After first-time setup, a library with a missing or foreign marker is refused | S:7406 | `test_library_identity.py:75`, `:90`, `:142` |
| Series file deletion and template renames need a fresh snapshot | S:3967, S:6971 | `test_deletion_confirmation.py:177`, `test_naming_templates.py:200` |
| Ledger and cover commit together | S:831 | `test_service.py:265` |

## 6. Traps

- **Lock order is reconciliation first, then mutation.** Never call `_request_komga_reconciliation` while holding `_mutation_lock`: a pending replacement receipt makes it wait for that same lock. The lock raises an error if one task takes it twice.
- `_locked` means "the caller holds the lock". `_reconcile_release_units` and `_relabel_reclassified_books` need it too, but have no suffix.
- `_replacement_receipt_path(organize=True)` can move a file.
- `_rerank_queued_jobs_locked` also cancels jobs. `mark_chapter_downloaded` also deletes queued jobs of the slot, even when only a hash changed.
- `create_manual_download_job` is also used by the automatic source upgrade (`tankarr/monitor.py:1400`). Such jobs have origin `upgrade`: re-ranking changes or cancels them (`_queued_upgrade_targets`), and leaves `manual` jobs alone.
- `enqueue_manga_deletion` does not take the lock, on purpose.
- `organize_library` returns a blocked report instead of raising. That report then blocks later changes.
- `_library_root` is the main library only. Code about one series uses `_series_root(manga)`, code about a path or a deletion receipt uses `_root_holding` or `_operation_root`, and a pass over the whole library uses `_library_roots` or `_series_folders`. The last one answers `None` for a folder that is not mounted: skip that series, its files are out of reach, not gone (`library_roots.py`).
- `_series_root` reads the folder from the row, never from the `manga` dictionary a caller fetched earlier: the series may have moved since (`library_move.py`). Work it out under `_mutation_lock`. A running download blocks a move, so its folder cannot change under it.
- Reader calls go through `self.reader` with the names from `_reader_key`, not through `self.komga` with a relative path (`rooted_reader.py`).
- Every step that retires, renames, overwrites or deletes a library file asks `readonly_guard.py` first: a read-only library may show the same files under another path. `adopted` is for a book a record names, `owned` for artwork and for a file that sits where a new one should go, `untracked_allowed` for files nothing claims. Call `record` after writing a file.
- `_library_root` may create or adopt the marker file on first use.
- Quality data is recorded after publication, outside the publication transaction.
- File work under the lock runs through `_finish_import_thread`, never on the event loop and never through a bare `asyncio.to_thread`: a cancelled request would release the lock while its thread still moves files.
- The built-in reader does not take `_mutation_lock` (`read_settled` in `native_reader.py`). It opens a book and then checks that the release row still names the same file. So the row must follow its file before another book may take the old path, as `_commit_library_relocation` does.
- Startup order matters: recover deletions, repair units, organize, apply titles, align the reader, prune and re-rank jobs, warm Wanted, start the worker (`tankarr/app.py:2204-2256`).

## 7. Where to add

| Feature | Hook |
|---|---|
| Users and requests | See [Users and access](access.md) and [Requests](requests.md). |
| Release tracking per language | Replace the single `preferred_language` in `refresh_manga` (S:2100), `create_manual_download_job` (S:2174), `create_missing_download_jobs` (S:2984), `_list_wanted_snapshot` (S:3535) and the import check (S:1054), together with DB:4199. Slot identity already includes language |
| Feed sync | New module. Match entries, save releases with `database.upsert_chapters`, then call `monitor.queue_missing(manga_id, chapter_ids)`. Do not create jobs directly |
| Quality profiles | Selection: `SourceRanking.sort_key` (`tankarr/source_ranking.py:399`) and DB:4199. Acceptance: `_settle_degraded_download` (S:2257). Upgrades: `source_upgrade.py`, called at `tankarr/monitor.py:1400`. Also align `_rank_replacement` (S:2832), `_wanted_ranking_revision` (S:391) and the Wanted cache key |
| Discovery | Outside this file. Use only `preview_catalogue` (S:736) and `CatalogueAdds.add` (`catalogue_add.py`) |

## 8. Safe first extraction

Move the stateless path helpers to `tankarr/library_paths.py`: `UnsafeLibraryPath` (S:117), the two artwork suffix sets (S:268-269), `_confined_library_path`, `_confined_artwork_sidecar` and `_confined_regular_file` (S:7528-7568). They use no service state and no lock.

- **Callers here:** imports, title rename, path resolution, organizer, deletion journal, reader sync and downloads.
- **Callers elsewhere:** `assemble.py:321` calls `_confined_library_path`. `app.py`, `assemble.py`, `assembly_batch.py` and `audit_actions.py` import `UnsafeLibraryPath`.
- **Compatibility:** import `UnsafeLibraryPath` back into `service.py` and keep one-line static methods on the class. `test_series_audit.py:51` and `test_readonly_libraries.py:542` call the method by its current name. There must be only one exception class, or `except` clauses stop matching.
- **Tests to run:** `test_deletion.py:739` and `:2494`, `test_readonly_libraries.py`, `test_series_audit.py`, `test_assemble.py`, `test_remote_assembly.py`, `test_organization.py`.
- **Next step:** `_fsync_directories` (S:8007), `_preflight_library_file_deletions` (S:8358) and `_remove_empty_directories` (S:8376) are also stateless and have no callers outside this file.
