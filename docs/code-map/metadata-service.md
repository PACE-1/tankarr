# Code map: tankarr/metadata/service.py (6,346 lines, fec3f23)

## 1. Purpose
`MetadataService` finds a series in the catalogues, caches each catalogue record, merges them into one canonical record, chooses covers, and publishes the result to files and Komga. `ArtworkStore` validates and normalises images.

Does not belong here: catalogue HTTP clients (`tankarr/metadata/<source>.py`), match scoring (`metadata/base.py`), page parsing for book boundaries (`metadata/book_boundaries.py`), Wanted decisions (`chapter_mapping.py`, `series_unit.py`), downloads.

## 2. Regions

| Lines | Main names | What it does |
| --- | --- | --- |
| 1-95 | constants | Match thresholds, policy versions, image limits |
| 96-426 | `SourceMatchOutcome`, `_source_failure_status`, `_unique_people`, `_catalogue_scope`, `_merge_external_links`, `_provider_correlations`, `_adult_age_rating` | Pure helpers |
| 427-731 | `ArtworkStore` | Host check, decode limits, 1000x1500 JPEG, atomic store |
| 732-812 | `_duplicate_work_key`, `_resolve_near_tie` | Settles near ties between candidates |
| 813-920 | `MetadataService.__init__`, `start`, `stop`, `set_komga`, `komga_sync_pending` | Lifecycle and pending flags |
| 921-1098 | `_run`, `start_bulk_refresh`, `_run_bulk_refresh_loop`, `run_cycle` | Background loop and bulk refresh |
| 1099-1203 | `preview_chapter_completeness` | Matching before Add; saves nothing |
| 1204-1272 | `_correlation_stub`, `_origin_correlations` | Link-only identities |
| 1273-1393 | `_refresh_chapter_map` | Saves book boundaries and official tracker fields |
| 1394-1623 | `_adopt_catalogue_identities`, `_effective_correlations`, `correlations_for`, `update_manual_correlations` | Exact IDs: adopted, provider and manual |
| 1624-1745 | `_series_lock`, `enrich_series`, `apply_cached_titles`, `_apply_canonical_title` | Locked entry point; title layer |
| 1746-2083 | `_enrich_series` | The whole pipeline for one series |
| 2084-2376 | `_match_source`, `_identity_collision_reason` | Search, score, accept or refuse |
| 2377-2494 | `_identity_queries`, `_work_identity`, `_persist_source_match` | Search evidence; record storage |
| 2495-2869 | `_enrich_volumes` | Per-book and per-issue metadata |
| 2870-3064 | `_artwork_candidate_records`, `_select_series_artwork` | Series cover candidates and choice |
| 3065-3330 | `_select_volume_artwork`, `_prepare_origin_cover`, `refresh_deferred_suwayomi_covers` | Book cover choice; download-source covers |
| 3331-3658 | `_extract_archive_cover`, `_readable_volume_books`, `_volume_books`, `_read_volume_sidecar` | Covers from local books and posters |
| 3659-3810 | `_adopt_volume_sidecar`, `_is_manual_artwork`, `_resolve_volume_key`, `_save_volume_artwork` | Manual-cover rules and saving |
| 3811-3898 | `require_import_artwork` | Import gate: a book needs a usable cover |
| 3899-4095 | `upload_volume_artwork`, `clear_volume_artwork`, `_publish_reader_artwork`, `_replace_volume_sidecar` | Manual book covers and poster files |
| 4096-4179 | `_origin_record` | The series' own row as a source record |
| 4180-4755 | `_merge_series` | Builds the canonical record |
| 4756-5043 | `sync_all_to_komga`, `sync_to_komga`, `_komga_update` | Reader sync with hash comparison |
| 5044-5230 | `_komga_series_payload`, `_komga_reading_positions`, `_komga_book_payload` | Pure payload builders |
| 5231-5336 | `metadata_for`, `artwork_response`, `artwork_candidates_for` | Read side for the API |
| 5337-5554 | `select_series_artwork`, `upload_series_artwork`, `_apply_artwork_metadata` | Manual series cover |
| 5555-5580 | `status` | State for the UI |
| 5581-5711 | `_cached_artwork`, `_artwork_candidate_signature`, `_artwork_quality` | Reuse and scoring |
| 5712-5971 | `_title_record_priority`, `_select_display_title`, `_without_redundant_title_qualifiers` | Title choice |
| 5972-6120 | `_record_priority`, `_standalone_publication_status`, `_corroborated_asian_origin` | Field authority; inferred status |
| 6121-6285 | `_resolve_work_type`, `_classify_content`, `_source_applicability` | Manga, webtoon, comic or book; which catalogues apply |
| 6286-6346 | `_cover_priority` | Cover authority per source |

## 3. Main flows

**Scheduled refresh**
1. `_run` waits 30 s, then calls `run_cycle(force=False)` every 300 s (`service.py:921`).
2. `run_cycle` takes `_refresh_lock` and lists series that are new, stale or carry an error (`service.py:1015`). Stale means older than the configured interval for a finished work, 24 h for others, 12 h within two days of a book's date.
3. Each series goes through `enrich_series`, one at a time. A failure is recorded and the loop continues.

**Enrich one series** (`service.py:1746`)
1. Build the origin record and exact correlations.
2. Drop cached records from an older match policy. Others stay until their catalogue has answered.
3. For each applicable catalogue: fetch by exact ID, or use `_match_source`. Each accepted record can supply exact IDs for later ones.
4. `_merge_series`, then `_refresh_chapter_map`, then the title.
5. Choose the series cover, save, then `_enrich_volumes`.
6. Publish to files, then to Komga.

**Automatic match** (`service.py:2084`)
1. Search by author (if supported) and by title and aliases.
2. Score; read full details for the best four.
3. Require 0.86 confidence and a 0.06 margin, or a resolved near tie.
4. Refuse an alias match whose ID already belongs to another local series.

**Book boundaries** (`service.py:1273`)
1. Store MangaUpdates release entries.
2. A completed series with an automatic map stops here unless forced, or unless `BOUNDARY_POLICY_VERSION` rose since the map was built.
3. Ask VIZ, Wikipedia and MangaDex separately and store one winning map. It replaces every automatic map; a source that failed keeps the map it gave before.
   The outcome of each source is recorded in `boundary_map`.
4. Copy official tracker fields into the canonical record.

**Manual cover:** take the series lock, normalise, save as manual, write the poster beside the book, publish.

## 4. State and locks
- Tables written: `metadata_source_record`, `series_metadata`, `volume_metadata`, `series_chapter_map`, artwork candidates and preference, Komga sync state, manual correlations. Assembly, import, audits and Wanted read them.
- Files: `<data>/metadata/artwork/`; posters beside managed `.cbz` books.
- `_refresh_lock`: one cycle at a time. `_series_locks`: one per series, for enrichment, correlations and covers.
- `task` is the loop; `bulk_task` is the queued refresh. A request made while it runs is merged into one follow-up.
- `_deferred_suwayomi_covers`: in memory only; the monitor drains it.
- `require_import_artwork` runs on the import thread and does not take the series lock.

## 5. Rules that must hold

| Rule | Enforced | Test |
| --- | --- | --- |
| Matching uses the source title, never the display title | `_manga_identity_title` 135 | `test_work_identity_never_feeds_a_previous_display_title_back_into_matching` |
| An old-policy record is not reused | 1775-1796 | `test_old_match_policy_cache_is_not_reused_when_provider_is_offline` |
| A completed "no match" removes the old identity | 1986-1992 | `test_successful_no_match_removes_stale_provider_identity` |
| Manual book covers survive refresh | 3092 | `test_manual_volume_cover_survives_catalogue_and_archive_page` |
| Manual series covers survive refresh | 3033 | `test_series_artwork_keeps_every_candidate_and_honors_manual_choice` |
| Artwork decoding is bounded | 507, 621 | `test_artwork_pixel_safety.py` |
| Adopted library roots are never written | 3571 (`_volume_books`) | `test_adopted_covers.py` |

Raise `MATCH_POLICY_VERSION` when matching rules change. Startup then forces a full refresh until one finishes without errors.

## 6. Traps
- A series cover candidate is downloaded once per address; a book's covers are compared again only when the list of candidates changes. Raise `ARTWORK_SELECTION_VERSION` when the scoring changes. A download source keeps one address for its cover, so only `force` reads that one again.
- `force=False` reuses an exact-ID record younger than `FRESH_RECORD` (6 h). An older one is replaced only after the catalogue has answered.
- A series with a saved error returns every cycle, not every refresh interval.
- `_refresh_chapter_map` changes `canonical` in place, so it must run before the save. The save then reconciles chapter numbering.
- `comicvine` in `_enrich_volumes` can hold the Metron client.
- Source priorities live in five tables: `source_order`, `_title_record_priority`, `_record_priority`, `_classify_content`, `_cover_priority`. A new source needs all five.
- `_volume_books` returns managed files only; `_readable_volume_books` includes adopted ones. Use the first for writes.
- `enrich_series` defaults to `force=True`; `run_cycle` defaults to `False`.

## 7. Where to add

| Feature | Hook |
| --- | --- |
| Release dates per language | Parse in the source client; store in a new dated table written beside `_refresh_chapter_map` (1273) and `_enrich_volumes` (2785). Do not reuse `series_chapter_map.release_date` |
| "New volume" events | Compare `previous` with `canonical` just before the save (2042-2050) |
| Discovery | Read stored related works and raw payloads in a separate module; `_merge_series` keeps few of them |
| Requests and users | Outside this file; call `enrich_series` after the series is added |
| Feed sync | Outside; trigger `enrich_series(force=True)` for affected series |
| Quality profiles | Not here |

## 8. Safe first extraction
Move lines 5044-5229 (the three Komga payload builders) with `_canonical_creator_credits` and `_book_external_links` into `metadata/komga_payload.py`. They are pure functions, called only by `sync_to_komga` (4908, 4909, 4928). `_merge_external_links` and the people helpers are shared: import them, or move them to a helper module first to avoid a circular import. Tests: `test_metadata.py` 1836 and 3167-3239; several call the methods on the class, so update them or keep aliases.

Second: `ArtworkStore` (427-729). Tests patch its limits by module path, so those patches must move too.
