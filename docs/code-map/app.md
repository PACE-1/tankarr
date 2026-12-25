# Code map: `tankarr/app.py`

Main at `fec3f23`, 6774 lines. Links are `file:line`; without a file name the line is in `app.py`.

## 1. Purpose

`app.py` builds the application. One factory, `create_app` (488), creates every service, connects them, defines the HTTP routes, owns the response caches and starts and stops the background work. Nearly everything after line 488 is a closure inside that factory.

Does NOT belong here: SQL (`database.py`), file and library rules (`service.py`), acquisition rules (`monitor.py`, `selection.py`), chapter and book counting (`chapter_mapping.py`, `series_units.py`), login rules (`auth.py`, `oidc.py`). A new group of routes belongs in its own module with a `register_*_routes` function.

## 2. Regions

| Lines | Main names | What it does |
|---|---|---|
| 1-236 | imports | Several more imports sit inside functions (for example 656, 1158, 6482, 6496). |
| 237-295 | `_torrent_client_url`, `_torrent_review_reason`, `_public_torrent_download`, `_public_match_review` | Shape torrent and review rows for the API. |
| 296-315 | `logger`, `STATUS_SNAPSHOT_SECONDS`, `EMPTY_METADATA_COVERAGE` | Module constants. Tests patch the interval. |
| 316-351 | `VersionedStaticFiles` | Serves frontend assets as immutable, using the `.gz` file when present. |
| 352-425 | `_metadata_api_message`, `_whole_number`, `_tell_both_counts` | Provider error text; book and chapter totals side by side. |
| 426-487 | `require_volume_number`, `_ascii_decimal`, `read_artwork_upload` | Input checks; cover uploads stop at 20 MiB. |
| 488-545 | `create_app` starts, `run_api_blocking`, `run_revision`, `snapshot_response` | Settings, three thread pools, ETag and gzip answers for snapshots. |
| 546-673 | `retire_stale_suwayomi_identities`, `bind_suwayomi_hooks`, `managed_library_reader` | Opens and migrates the database, then builds the core services. |
| 674-761 | `schedule_author_refresh`, `schedule_release_source_discovery` | One-off tasks after a series is added. |
| 762-788 | download clients, `SuwayomiRuntime`, `_publish_catalogue_status` | Clients and the managed Suwayomi process. |
| 789-849 | `_refresh_status_snapshot`, `start_status_snapshot`, `cached_metadata_status` | A thread that prepares the System page numbers. |
| 850-1146 | `maintain_managed_suwayomi`, `suwayomi_work_busy`, `maintain_suwayomi_catalogue`, `suwayomi_maintenance_loop`, `start_managed_suwayomi` | Update, clean and compact managed Suwayomi. |
| 1147-1167 | `TorrentManager`, `TranslationAcquisition`, `AuthenticationManager`, `UpdateChecker` | Remaining services and their links to each other. |
| 1168-1221 | `attach_series_artwork`, `attach_volume_artwork`, `_unit_context` | Cover URLs; sets the module global `series_unit.unit_context` (1220). |
| 1222-1387 | `refresh_installed_sources`, `ensure_official_extensions`, `install_language_catalogue`, `seed_source_standings` | Installed sources and extensions. |
| 1388-1441 | `decorate_manga`, `ResponseSnapshots` | Full decoration of one series; on-disk snapshots. |
| 1442-1602 | `decorate_library_manga`, `render_library_payload`, `cached_library_payload` | Library cache. |
| 1603-1843 | `render_series_snapshot`, `current_series_revision`, `cached_series_payload` | Series page cache. |
| 1844-2044 | `render_wanted_payloads`, `refresh_wanted_payloads`, `cached_wanted_payload` | Wanted cache. |
| 2045-2288 | `enabled_search_language`, five loops, `initialization_loop` | Language check, periodic loops and startup recovery. |
| 2289-2401 | `lifespan` | Starts and stops the tasks. |
| 2402-2446 | `FastAPI`, middleware, `app.state`, OIDC | Builds the app object. |
| 2447-2535 | authentication routes | Login, logout, API key. |
| 2536-2656 | `reader_alignment_status`, `render_health`, `system_ready` | Health and readiness. |
| 2657-2794 | `catalogue_source`, `catalogue_record`, `add_catalogue_work`, `import_list` | Shared add path; import-list routes. |
| 2795-2935 | `search`, author routes | Catalogue search and authors. |
| 2936-3131 | `list_manga`, `add_manga`, `_proxy_cover`, `get_manga` | Library, add, covers, series page. |
| 3132-3401 | metadata and artwork routes, `adopt_catalogue` | Correlations, covers, thumbnails. |
| 3402-3622 | deletion, `series_units`, `comic_editions_preview`, duplicates | File removal and unit views. |
| 3623-3821 | `update_manga`, `rename_manga`, `search_missing` | Edit a series; search it. |
| 3822-4038 | `add_release_source`, `release_source_candidates` | Source mappings by hand. |
| 4039-4393 | `search_chapter_releases`, `automatic_search_chapter`, `list_chapters`, `download_chapter` | Slot search and direct downloads. |
| 4394-4586 | torrent and blocklist routes | Search, grab, adopt, import, retry, discard. |
| 4587-4715 | job, review and alert-dismiss routes | Queue control. |
| 4716-4811 | `list_wanted`, page quality, content alignment, monitor status | Wanted and quality. |
| 4812-5137 | `system_alerts`, `wanted_alert_cache`, `system_status` | Alerts and the System page. |
| 5138-5248 | `backup_lock`, logs, backups, `providers_status` | Operations. |
| 5249-5426 | `put_app_settings`, `_sync_komga_from_reader` | Saves settings and applies them live. |
| 5427-5558 | `test_reader`, `discover_reader` | Reader connection test and discovery. |
| 5559-5813 | `_managed_suwayomi_session`, `_adopt_managed_suwayomi`, Suwayomi routes | Control of the managed server. |
| 5814-6083 | `test_*` routes | Connection tests for each integration. |
| 6084-6229 | monitoring patches, import routes | Monitoring per chapter or volume; imports. |
| 6230-6396 | `adopt_catalogue_series`, `adoption_groups`, read-only library routes | Read-only libraries. |
| 6397-6456 | monitor run, folder cleanup, orphans, naming, organize | Library maintenance routes. |
| 6457-6500 | `operation_probes`, `register_*` calls | Attaches routes of other modules. |
| 6501-6726 | `TaskRegistry`, `_*_status`, `_*_now`, task routes | Ten tasks on the System page. |
| 6727-6774 | `collect_metrics`, `/assets`, `spa`, `start_status_snapshot` | Metrics, frontend, status thread, return. |

### Routes in this file

| Group | Path (decorator line) |
|---|---|
| Auth | `/api/auth/` status 2447, login 2456, logout 2512, api-key 2525, regenerate 2530 |
| Health | `/api/health` 2581, `/api/system/health` 2585, `/api/ready` 2589, `/api/system/ready` 2597, `/metrics` 6739 |
| Import lists | `/api/import-lists/anilist` 2742, sync 2749, preview 2766, retry 2782 |
| Search, authors | `/api/search` 2795; `/api/authors` 2841, 2861, 2907, 2925 |
| Series | list 2936, preview 2951, manual add 2979, add 2994, get 3083, reader-link 3119, edit 3623, rename 3736, search 3760, refresh 4338, chapters 4351 |
| Metadata, covers | cover 3077; `/api/metadata/` status 3132, audit 3136, refresh 3288; per series 3142, 3149, 3161, 3168; artwork 3186, 3193, 3209, 3224, 3240, 3255; served images 3292, 3347, 3361, 3387 |
| Deletion, files | preview 3402, series 3420, chapter 3456, chapters 3475, volume 3497, duplicates 3576, 3593 |
| Unit views | units 3529, comic-editions 3542 |
| Source mappings | delete 3822, add 3837, candidates 3933, clear preference 4029 |
| Slot search, download | 4039, 4192; `/api/chapters/{id}/download` 4376 |
| Torrents | search 4394, grab 4411, discovered 4431, list 4453, foreign 4467, adopt 4481, import 4495, retry 4544, contents 4561, discard 4574; blocklist 4527, 4533 |
| History | `/api/history`: finished jobs and releases, filtered, sorted and paged |
| Jobs, reviews | jobs 4587, 4597, 4645, 4651, 4673, 4680, 4694, 4707; reviews 4601, 4605, 4631; dismiss alert 4638 |
| Wanted, quality, monitoring | wanted 4716, 4738; page quality 4746, 4791; alignment 4764, 4777; monitor 4808, 6397; monitored 6084, 6097 |
| System | status 5038, Komga refresh 5129, logs 5143, 5151, 5162, backups 5176, 5189, 5197, providers 5212, tasks 6708, 6712 |
| Settings | read 5249, save 5253, discover 5555; tests: reader 5427, provider 5814, Prowlarr 5891, Internet Archive 5913, Komga 5927, qBittorrent 5953, SABnzbd 5982, ntfy 6009, channel 6021, metadata 6034 |
| Suwayomi | `/api/system/suwayomi` 5625, install 5629, restart 5650, stop 5662, extensions 5668, languages 5691, update 5703, icon 5711, set extension 5743, test 5760 |
| Import | scan 6111, uploads 6118, 6122, 6159, 6166, start 6176, manual 6196, status 6226 |
| Read-only libraries | 6230, 6234, 6245, scan 6258, matches 6269, adopt 6322, jobs 6340, 6361, 6368, volumes 6375, 6389 |
| Library | adopt-catalogue 3276, cleanup 6405, 6412, orphans 6421, 6425, naming 6432, 6439, organize 6450 |

### Routes registered from other modules

| Registered at | Module | Routes and behaviour |
|---|---|---|
| 2443 | `oidc.py` | Login 194 and callback 220. |
| 6471 | `operations.py` | Maintenance 365, 371; preflight 396, 400; diagnostics 452; library list 487, 493, 510; acquisition preview 550; reader alignment 570; library repair 590, 600. Receives the `add_manga` and `get_manga_reader_link` handlers as functions. |
| 6484 | `library_root_routes.py` | `/api/library/roots` GET, POST, PUT, DELETE. Additional library folders, changed under the mutation lock. Also `/api/manga/{id}/move` and `/api/library/moves` for `library_move.py`. |
| 6484 | `chapter_recovery.py` | POST `recover-chapters` 121. Queues chapters for a series counted in books, without changing its format. Refused when complete volumes are enforced or a book download is active. |
| 6485 | `operator_map.py` | `chapter-map` GET 448, PUT 487, DELETE 557: read, change or remove the operator's book boundaries. PUT `chapter-map/ocr` 505 replaces the `ocr` source directly; it has no preview. |
| 6486 | `verified_books.py` | GET `verified-books` 212; `volumes/{volume}/verification` PUT 219, DELETE 231. A proof binds a digest, a volume and its mapped chapters. A wrong digest or map gives 409. |
| 6487 | `native_reader.py` | Bookmarks 357, 607, 612; index 387, 391, 395, 428; books and pages 579, 584. |
| 6488 | `assemble.py` | POST `volumes/{volume}/assemble` 765. Builds one book from chapter files, imports it, then recycles the chapters. Can accept a book packaged elsewhere (`prepared_upload_id`). |
| 6492 | `assembly_batch.py` | POST `assemble` 165 for every ready book of a series. `run_automatic` 104 runs from the monitor cycle (`monitor.py:865`). |
| 6495 | `audit_actions.py` | Audit 306, thumbnail 319, retire 362, reject-source 380. |
| 6498 | `translation_routes.py` | List 15, search 19, retry 31, cancel 48, upload 60. An upload is staged for translation, never imported as it is. |

Chapter map (not OCR), recovery, assembly and audit actions share one pattern: call with `dry_run=true`, receive `confirmation_snapshot`, send it back to commit. The signing key is made per process, so a restart invalidates open previews.

## 3. Main flows

**Construction**
1. Create folders and thread pools (490-501).
2. Load secret overrides, open the database, back up before a migration, apply saved settings, ensure a login exists (546-550).
3. Build providers, reader, `TankarrService`, metadata, worker, monitor, importer and maintenance (568-673).
4. Build download clients, Suwayomi, torrents, translation and authentication (762-1164).
5. Load saved snapshots, define loops and `lifespan`, add middleware, define routes.
6. Register other modules, the tasks and the frontend; start the status thread (6457-6773).

**Startup** (`lifespan`, 2289)
1. Install `blocking_executor` as the loop's default pool.
2. Mark recovery, organization and alignment as not finished, so file changes and readiness stay closed.
3. In restored safe mode, start no lifecycle task. Otherwise create the tasks of section 4.
4. Wait at most 0.25 s for initialization, then accept requests.
5. `initialization_loop` (2192) runs in this order: recover quarantined files, repair release units, organize the library, apply cached titles (organize again if any changed), align the reader if it gates readiness, prune and re-rank jobs, warm Wanted.
6. It then starts worker, translations, monitor, metadata and torrents, resumes imports, syncs authors and builds the Library payload. A blocked step or an error repeats the whole sequence after 30 s.

**Shutdown** (2371)
1. Cancel lifecycle and tracked one-off tasks; await each. A task that had already failed is logged. So is a failing step below, and the next step still runs.
2. Stop monitor, translations, torrents, metadata, importer, read-only libraries, worker, in that order.
3. Close the Suwayomi runtime, stop the status thread, close current and retired providers once each, then qBittorrent and SABnzbd.
4. Shut down the API, revision and blocking pools; close the database last.

**Add a catalogue series**
1. `add_manga` (2995) checks the language and loads `catalogue_record` (2665).
2. `add_catalogue_work` (2679) writes the series and schedules its authors.
3. `schedule_release_source_discovery` (705) pins the identity, installs official extensions, finds sources, then queues and searches if asked. The response does not wait for this.

**Read the library or a series**
1. `list_manga` (2937) or `get_manga` (3084) compares revisions.
2. An unchanged payload is served from memory, or answered with 304.
3. While downloads run, an older complete payload may be returned and a refresh scheduled. `fresh=true` waits for a current one.

**Save settings**
1. `put_app_settings` (5254) calls `update_settings`, which validates and stores.
2. It copies rankings to `database`, restarts the monitor, reconfigures Suwayomi, replaces providers under `provider_reload_lock`, and swaps the reader.
3. Replaced providers stay open in `retired_providers` until shutdown, because a running job may still use them.

## 4. State and locks

| State | Line | Notes |
|---|---|---|
| `blocking_executor` | 495 | Two threads; also serves every `asyncio.to_thread`, including other modules. |
| `api_executor`, `revision_executor` | 498, 499 | Two threads for rendering; one for revision checks. |
| `provider_reload_lock`, `retired_providers` | 592, 591 | Settings save and Suwayomi adoption. |
| `discovery_tasks` | 674 | One-off tasks cancelled at shutdown. |
| `status_snapshot`, `status_snapshot_lock` | 789, 798 | Written by the status thread. |
| `installed_sources_cache` | 1208 | Refreshed hourly on demand; also sets `database.deprioritised_sources`. |
| `library_cache`, `library_cards`, lock | 1443, 1449, 1448 | One encoded card per series. |
| `series_cache`, lock | 1603, 1604 | 32 entries. |
| `wanted_cache`, lock | 1865, 1874 | The compact payload is persisted; the full one is built on request. |
| `cover_cache` | 3047 | 256 covers. |
| `wanted_alert_cache` | 5036 | Avoids repeating `list_wanted` for alerts. |
| `backup_lock` | 5138 | One manual backup at a time. |

`service._mutation_lock` protects library changes. `app.py` never takes it: `service.py` and the registered modules do. `app.state` (2423-2445, 2740, 6494, 6495) exposes the services; `native_reader.py` and the tests use it.

**Tasks created by `lifespan`**

| Task | Schedule |
|---|---|
| `initialization_loop` 2192 | Once; retries after 30 s |
| `run_indexer` (`reader_scan.py:296`) | After initialization; every 30 s, at most 40 books per pass |
| `library_maintenance_loop` 2106 | Every 60 s; alignment every 1800 s, with back-off of 2 to 30 min after a failure |
| `translation_strip_loop` 2077 | After 15 min; one file every 2 s, hourly when done |
| `series_deletion_loop` 2067 | Every 5 s |
| `author_maintenance_loop` 2143 | After 10 s; one author every 2 min, credits hourly |
| `import_list_loop` 2171 | After 60 s; checks every minute, syncs at the configured interval |
| `suwayomi_maintenance_loop` 1109 | After 10 min; server daily, catalogue at its interval |
| `updates.run`, `maintenance.run` | Own schedules in their modules |
| `suwayomi_runtime.idle_loop` or `start_managed_suwayomi` 1134 | Managed mode: the first when idle shutdown is on, otherwise the second if installed |

One-off tasks: author refresh 696, add-time discovery 758, library 1571, series 1814 and Wanted 1974 refreshes, Komga full sync 5371, Suwayomi restart 5314 and 5322. The restart tasks are not in `discovery_tasks`. Worker, monitor, metadata, torrents, translations, importer and read-only libraries own further tasks in their modules.

## 5. Rules that must hold

| Rule | Enforced at | Test |
|---|---|---|
| No file change before recovery and organization succeed. | 2292-2306; `service.assert_mutations_allowed` | `test_startup_lifecycle.py`, `test_deletion.py` |
| Readiness opens only with a running worker and warm Wanted. | `system_ready` 2598 | `test_startup_lifecycle.py:19` |
| Release units are repaired before files are organized. | 2192 (`initialization_loop`) | No dedicated ordering test found |
| Restored safe mode starts no automation. | 2316; `RestoreSafetyMiddleware` | `test_operator_workflows.py:276` |
| A cached payload keeps the revision read before rendering, so a concurrent change causes another refresh. | 1530, 1931 | `test_read_model_cache.py:322` |
| Library and Wanted read their inputs and revisions in one database snapshot. | 1490; `service.list_wanted` | `test_read_model_cache.py:257`, `:308` |
| Confirmed actions are checked again before commit. | `operator_map.py`, `assemble.py`, `chapter_recovery.py`, `audit_actions.py` | `test_operator_chapter_map.py:95`, `test_assemble.py:255`, `test_chapter_recovery.py:133`, `test_audit_actions.py:106` |
| Assembled chapters are recycled only after the book is committed and checked. | `assemble.py` `_publish_and_retire` | `test_assemble.py:375`, `:414` |
| Download references never leave the API. | 269, 279 | `test_app_e2e.py:1484` (reviews) |

## 6. Traps

- Middleware runs in reverse order of `add_middleware` (2408-2422). The last one added is outermost.
- The SPA catch-all (6761) must stay the last GET route. It exists only if the frontend build exists. Its `page` convertor leaves out `/api` and `/opds`, so an unknown path there is a 404.
- `/api/jobs/summary` must stay above `/api/jobs/{job_id}`.
- `suwayomi_runtime` (766) is used by closures defined earlier. Do not call `bind_suwayomi_hooks` before 775.
- Every route needs a line in `route_policies.py`. Without one `AccessMiddleware` answers 403, also to an administrator.
- `create_app` starts a thread and sets `series_unit.unit_context`. Two apps in one process share that global: the last one wins.
- `operational_series_revision_change` (1756) uses positions 1, 7 and 9 of the revision tuple. Changing `Database.manga_revision` means changing this too.
- The `provider` variable (593) is fixed at construction. Use `providers` to see changes from Settings.
- A setting that changes a payload must be part of its revision (1530, 1733, 1922).
- `system_alerts` ignores its `jobs` argument.
- "Komga" in `service.komga`, `last_komga_library_alignment` and similar names means any managed reader.
- `decorate_manga` runs database work on the event loop when a route calls it directly.
- Long work through `asyncio.to_thread` shares two threads with everything else.
- `search_chapter_releases` reads indexed sources; only torrent indexers are asked live. `automatic_search_chapter` can start a download.

## 7. Where to add

| Feature | Hook |
|---|---|
| Users | See [Users and access](access.md): one line per route in `route_policies.py`, the user through `CurrentUser`. |
| Requests | New `requests_routes.py`, registered near 6498. Approval calls `add_catalogue_work` 2679, as `import_list_add_work` 2718 does. |
| Releases per language | Data in `database.py`; tracking in `monitor.py` and `ReleaseSourceManager`. Today one `preferred_language` drives `render_series_snapshot` 1663, `update_manga` 3624 and `add_release_source` 3838. Add new fields to the series revision. |
| Feed sync | New module, constructed near 663. Start it in the `lifespan` list (2324) and add a `ScheduledTask` (6624). Match through `release_sources`; queue through `monitor`. |
| Quality profiles | Rules in `selection.py`. Copy settings to `database` at 551 and again at 5272. Accept a profile in `add_manga` 2995 and `update_manga` 3624. |
| Discovery | New route module using `catalogue_source` 2657 and `database.catalogue_identity_owners`. Return `catalogue_card` rows, as `search` 2796 does, so Add works unchanged. |

## 8. Safe first extraction

Move lines 237-293 to `tankarr/torrent_presenter.py`. The four functions are pure and use only their arguments.

- `_public_torrent_download`: called at 4417, 4439, 4465, 4485, 4513, 4547 and 4624. It calls the first two helpers.
- `_public_match_review`: called at 4603.
- Tests: `test_torrents.py:1025` and `test_app_e2e.py:1489` import from `tankarr.app`. Update them or keep a re-export.

A good second step is logs and backups (5138-5211) as one `register_*_routes` function that receives `settings` and `backups`. `_list_backups` is also used by `system_status`, so return it. Tests: `test_logs.py`, `test_system.py`, `test_operator_workflows.py`.
