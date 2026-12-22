# Frontend map: series page, settings page, API client, types, shared components, styles

Main at fec3f23. Paths are relative to `frontend/src/`. Short names: `SeriesPage` = `pages/SeriesPage.tsx`, `SettingsPage` = `pages/SettingsPage.tsx`.

## 1. Purpose

- `SeriesPage`: one library series, its actions and its dialogs. Book and chapter grouping belongs in `components/SeriesUnitGroups.tsx`; counting rules belong in the backend and `seriesStatus.ts`.
- `SettingsPage`: a form generated from the `SECTIONS` table, plus connection tests. Validation and secret masking belong in the backend (`tankarr/settings_store.py`).
- `api.ts`: the HTTP client, its ETag cache and the shared library snapshot. No UI and no translated text.
- `types.ts`: hand-written payload types. Nothing checks them against the backend.
- `components.tsx`: icons, routing, contexts, `Cover`, `Modal`, formatting. No page logic.
- `styles.css`: the only stylesheet. No component-scoped CSS exists.

## 2. Regions

### pages/SeriesPage.tsx (2844 lines)

| Lines | Main items | What it does |
| --- | --- | --- |
| 1-112 | imports, `FileDeletionTarget`, `ACTIVE_JOB_STATUSES`, volume artwork helpers | Local types, constants and small lookups |
| 113-194 | `preferredRelease`, `coverageLabel`, `describeCount`, `describeCorroboration` | Release choice and catalogue agreement text |
| 195-308 | `SeriesPage` state, `load`, `loadJobs`, mount effect | State, request ownership, abort on leave |
| 309-389 | reader link effect, polling effect, `chapterJobs`, `readerBooks` | Background refresh and lookup maps |
| 390-430 | early returns, derived values | Missing, error and loading states; display values |
| 431-578 | `run`, `searchAllMissing`, `searchOneMissing`, `refreshMetadata`, `previewDuplicateRetirement`, `deletionNotice` | Action handlers |
| 579-788 | hero JSX | Cover, status pills, authors, description, links |
| 789-867 | toolbar JSX | Refresh, searches, edit, audit, boundaries, reader, delete |
| 868-931 | panels and banners | Pack search, source picker, translation, notices |
| 932-986 | `SeriesUnitGroups` wiring | Book and chapter callbacks, row rendering |
| 987-1171 | dialogs | Search, audit, recovery, map, metadata, covers, edit, delete |
| 1172-1407 | `correlationOriginLabel`, `ArtworkChooserModal` | Choose or upload the series cover |
| 1408-1602 | `MetadataSourcesModal` | Pin or clear a catalogue identity |
| 1603-1919 | `torrentStatusPill`, `SeriesPackSearchPanel` | Pack search, grab, import, retry, discard |
| 1920-2131 | `ChapterRows` | One chapter row: monitor, status, actions |
| 2132-2658 | `EditModal` | Title, credits, reading mode, status, totals, language, monitoring |
| 2659-2792 | `FileDeleteModal`, `DeleteModal` | File deletion and series deletion |
| 2793-2844 | `formatChapterList`, `renderInline`, `renderDescription` | Text rendering, no raw HTML |

### pages/SettingsPage.tsx (2017 lines)

| Lines | Main items | What it does |
| --- | --- | --- |
| 1-45 | `FieldDef`, `SettingsTab`, lazy `BackupPanel` | Field model |
| 46-81 | `InterfaceLanguageSection` | Per-browser language; reloads the page |
| 82-120 | `TABS`, `SectionDef`, `CatalogOption` | Tab list and section model |
| 121-245 | `formatBytes`, `browserRootForReader`, `csvValues`, `CatalogSelector` | Helpers and the comma-list picker |
| 246-1058 | `SECTIONS` | All fields: translation 248, retention 273, security 282, general 323, sources 419, Suwayomi 483, archive.org 576, Prowlarr 590, metadata 636, import lists 658, reader 692, torrent client 845, Usenet client 898, notifications 933 |
| 1059-1066 | `NOTIFICATION_CHANNEL_KEYS` | Fields sent by each channel test |
| 1067-1175 | component state, `load`, dirty tracking, guard | Loads settings and computes changes |
| 1176-1231 | picker options, `toggleSearchLanguage` | Values derived from the draft |
| 1232-1549 | `save`, tests, import list actions, API key actions, `discoverReader`, `discard` | Handlers |
| 1550-1601 | header and tab navigation | Select on narrow screens, buttons on wide |
| 1602-1785 | generic field renderer | One control per `FieldDef.kind` |
| 1786-1991 | section extras, save bar | Test buttons, Suwayomi manager, API key block |
| 1992-2017 | `ChapterQueue` | Reader chapter index summary |

### api.ts (991 lines)

| Lines | Main items | What it does |
| --- | --- | --- |
| 1-110 | imports, event types, `ApiError` | Shared types |
| 111-160 | cache maps, `publishLibrary`, `invalidateSnapshots` | Cache state and invalidation |
| 161-262 | `performRequest`, `request` | Fetch, ETag, timeout, 401 event, GET sharing |
| 263-308 | `loadLibrary`, `libraryStore` | Shared library list |
| 309-362 | `api`: translation, auth, health, search, library, reader, preview, authors | Reads |
| 363-520 | add, source mapping, update, rename, search, refresh, metadata, artwork | Series mutations |
| 521-714 | downloads, torrents, deletion, reviews, jobs, Wanted, system | Operations |
| 715-738 | settings read, audit, assembly, units, duplicates, chapter map | Series tools |
| 739-895 | settings write and tests, Suwayomi, AniList | Configuration |
| 896-991 | import, read-only libraries, backup, maintenance, acquisition | Library tools |

### types.ts (1824 lines)

| Lines | Content |
| --- | --- |
| 1-372 | Monitoring, publication, counts, auth, metadata, artwork, correlations |
| 373-535 | Chapters, slots, chapter index, chapter map, source mappings |
| 536-719 | `MangaSummary`, `Manga`, rename, completeness, preview, search |
| 720-850 | Release match, deletion, organization, `Job` |
| 851-984 | Torrent releases, searches and downloads |
| 985-1134 | Library alignment, `Health`, `MonitorStatus` |
| 1135-1342 | Orphans, Wanted, tasks, probes, backups, `SystemStatus` |
| 1343-1419 | Settings and reader |
| 1420-1590 | Imports and read-only libraries |
| 1591-1734 | Suwayomi runtime, queue, `MatchReview`, author page, torrent contents |
| 1735-1824 | Units, duplicates, assembly, audit, recovery |

### components.tsx (817 lines)

| Lines | Main items | What it does |
| --- | --- | --- |
| 1-210 | `ICON_PATHS`, `Icon` | Inline SVG icons |
| 211-317 | `Pagination`, `Logo` | Paging scrolls the nearest `.content` |
| 318-458 | `LANGUAGES`, `MONITOR_OPTIONS`, formatters | Labels, dates, bytes, chapter order |
| 459-551 | `Route`, `parseRoute`, `useHashRoute`, `navigate` | Hash routing |
| 552-577 | `AppContext`, `AppActionsContext`, `useApp` | Shared state and actions |
| 578-623 | `ProgressBar`, `StatusPill`, `jobStatusPill` | Status display |
| 624-723 | `artworkThumbnailUrl`, `Cover`, `Spinner`, `EmptyState` | Covers and placeholders |
| 724-817 | `openDialogs`, `Modal` | Dialog stack, focus trap, viewport sizing |

### styles.css (5159 lines)

| Lines | Content |
| --- | --- |
| 1-335 | Tokens, base, sidebar, topbar, content area |
| 336-727 | Built-in reader and its touch overrides |
| 728-1122 | Titles, buttons, inputs, login, toolbars, pills, progress |
| 1123-1350 | Poster grid, cover fallback, result cards |
| 1351-1609 | Series hero, pack search |
| 1610-1986 | Tables, volumes, Wanted, system panels |
| 1987-2606 | Modals, forms, setting controls, deletion preview |
| 2607-2791 | Toasts, banners, empty states, 860px rules |
| 2792-3419 | Monitor toggle, import, artwork, Suwayomi, settings layout, alerts |
| 3420-3776 | 620px rules, author page |
| 3777-4272 | List navigation, pagination, filters, Wanted and Activity tables |
| 4273-4464 | 1100px: tables become cards |
| 4465-4845 | 620, 480, 360 and 720px rules |
| 4846-5014 | Book rows and row menus |
| 5015-5159 | Touch navigation (900px), final 620px rules, API key, log, demo banner |

## 3. Main flows

**Open and refresh a series**
1. `load` (`SeriesPage:233`) requests `api.manga` (compact) and `api.seriesUnits` in parallel. Either can fail alone.
2. An ordinary poll joins pending work. `load(true)` aborts it, so an old reply cannot overwrite an edit.
3. The effect at `SeriesPage:338` polls every 30 s, 10 s with active jobs, 60 s when hidden. Jobs poll every 6 s.

**Run a series action**
1. A button calls `run` (`SeriesPage:432`), which sets `busy` and awaits the API call.
2. It shows the toast, then reloads series, series jobs and global jobs. On error it returns `null`; the file delete dialog then stays open.

**Edit a series**
1. `EditModal.save` (`SeriesPage:2231`) checks title and total.
2. It calls `renameManga` first (this moves files), then sends only changed fields with `updateManga`.
3. The two calls are not atomic.

**Read through the cache**
1. `request` (`api.ts:248`) shares identical GETs that have no abort signal.
2. `performRequest` (`api.ts:162`) sends `If-None-Match` and reuses the cached value on 304.
3. A successful mutation outside the exempt paths (`api.ts:230`) calls `invalidateSnapshots`, which raises `cacheEpoch`. If the library is subscribed, it reloads.

**Save settings**
1. `changes` holds only values that differ from the loaded ones (`SettingsPage:1156`).
2. `save` (`SettingsPage:1233`) sends them. `load(submittedValues)` keeps edits typed while the request ran.
3. A change to method, username or password reloads the page.

**Navigate**
1. `useHashRoute` (`components.tsx:524`) sends the cancelable event `tankarr:before-navigation`.
2. `useUnsavedChangesGuard` may cancel it and restore the old URL.

## 4. State and background work

There are no locks or tables here. The owned state is:

| State | Owner | Also used by |
| --- | --- | --- |
| `responseCache` (32 entries), `pendingReads`, `cacheEpoch` | `api.ts:112-135` | Every `api` call |
| `librarySnapshot` and listeners | `libraryStore`, `api.ts:299` | `useLibrary`, header search, Library, Import |
| `seriesRequest`, `jobsRequest`, `duplicatePreviewRequest` | `SeriesPage:229-231` | Series page only |
| Pack download poll (4 s) | `SeriesPackSearchPanel` | None |
| `openDialogs` stack and body scroll lock | `components.tsx:725` | Every `Modal` |
| Toasts, health, job summary | `App.tsx`, through the contexts | Every page |
| Advanced switch, locale | Browser local storage | `SettingsPage`, `i18n` |

## 5. Rules that must hold

| Rule | Enforced at | Test |
| --- | --- | --- |
| File deletion sends the exact IDs that were shown | `SeriesPage:1143-1159`; the server rejects a stale list | `SeriesPage.units.test.tsx` (duplicates) |
| Duplicate files go to the recycle bin (`recycle=true`) | `api.ts:727` | `SeriesPage.units.test.tsx` |
| A saved chapter map replaces the full list and needs a preview snapshot | `api.ts:715-738`, `ChapterMapEditor` | `api.chapter-map.test.ts`, `ChapterMapEditor.test.tsx` |
| A late reply never replaces another series | `isCurrent`, `SeriesPage:243`; route key in `App.tsx:242` | `SeriesPage.units.test.tsx`, `SeriesPage.pack-search.test.tsx` |
| A total override belongs to one unit | `expected_count_unit_override`, `SeriesPage:2163` | `SeriesPage.edition.test.tsx` |
| Masked secrets are sent only if edited | `changedEntries`, `SettingsPage:1156` | No direct test found |
| Text uses `t`, `tn` or `msg` with literal keys | `scripts/i18n-check.mjs` | `i18n/index.test.tsx`, the check script |

## 6. Traps

- `api.manga` always asks for the compact payload. It has no `chapters`, and slot releases omit `page_quality` and `source_key`, although the types allow them. Unit tests that supply `chapters` hide this.
- `Manga.chapters` therefore looks usable but is undefined in the running page. Take files from the units payload or a dedicated endpoint.
- `/units` releases carry no `page_quality` either.
- Hooks in `SeriesPage` must stay above the early returns at line 391.
- `refreshMetadata` handles its own errors, so the surrounding `run` still reports success.
- The pack panel polls active statuses only. Finished and failed rows disappear.
- `ChapterRows` accepts `isExpanded` and `onToggleExpand` but ignores them.
- Settings extras match the English `section.title` (for example `"Reader"`). Renaming a title removes its buttons without an error.
- `reader_url` and similar keys appear in several fields. Only `visibleWhen` keeps their element IDs unique.
- A field missing from the backend settings view is hidden without an error (`SettingsPage:1622`).
- Settings that hold a byte count use `displayDivisor`; the draft keeps bytes.
- `IconName` accepts any string. A wrong name compiles.
- `Cover` infers its thumbnail width from the CSS class name.
- `jobStatusPill` labels `completed` as "Imported"; `torrentStatusPill` labels it "Downloaded".
- `Modal` renders in place, not through a portal. It sits above toasts (z-index 200 against 100).
- `.history-table` card rules select English `data-label` values, but the page translates those labels. Use classes for new tables.
- `--border-strong` and `--bg-input` are used but never defined.
- In `styles.css` later media queries win. The mobile navigation rules at 5015 override older sidebar and settings navigation rules at 2745.

### Type drift against the backend

| Type | Difference |
| --- | --- |
| `Health` | Backend also sends `restored_safe_mode`, `auth_configured`, `auth_method` |
| `MonitorStatus` | Missing `last_cycle_checked`, `last_cycle_deferred`, `suwayomi_catalogue` |
| `AuthStatus` | The login reply has only `authenticated`, `method`, `username`; `configured` is typed as required |
| `WorkGroup`, `SearchResponse` | `works` repeats `results`; `sources` is never sent; `releases` and `release_matches` are always empty |
| `LibraryCountSummary` | `edition_split` is always null in this version, so its text in `EditModal` never shows |
| `TorrentDownload` | `source` omits `internetarchive`; `selected_paths` and `assigned` are untyped |
| `ImportState` | Missing `reused`, `resumable`, `completed_paths`, `completed_groups` |
| `SeriesUnits` | Missing `chapter_sequence_end`, `sync`; `reader_alternate` on chapters is untyped |
| `ChapterIndex` | Missing several fields, including `reference_kind`, `latest_chapter`, `mapped_chapter_slots` |
| `Manga` | Missing `publication_signals`, `publication_pause` |
| `updateManga` argument | Omits `category_override` and the verified chapter count fields, which the endpoint accepts |
| Refresh result | Backend also sends `pages_counted`, `baseline` |

These `api` methods have no caller in the UI: `removeReleaseSource`, `metadataStatus`, `grabDiscoveredTorrent`, `torrentContents`, `deleteMangaPreview`, `deleteDuplicateFiles`, `refreshKomga`, `testNtfy`, `testKomga`, `readOnlyLibraryScan`, `readOnlyLibraryAdopt`, `previewLibraryList`, `importLibraryList`, `applyMaintenanceRepair`, `previewRepair`, `applyRepair`, `readerAlignment`.

## 7. Where to add

| Feature | Place |
| --- | --- |
| Users and requests | Server permissions first. Then `AuthStatus` (`types.ts:54`), `AppState` (`components.tsx:553`), `NAV_ITEMS` and `PageRouter` (`App.tsx:216-262`), 403 handling beside 401 in `performRequest`. Reuse `AddModal` (`pages/AddPage.tsx`) to approve. |
| Release tracking per language | `preferred_language` is one value: change `Manga`, the units request (`api.ts:725`), the language field in `EditModal` (2620), and the row rendering at `SeriesPage:960`. |
| Feed sync | A `SectionDef` near `SettingsPage:658`, a tested key list, and an extras block beside the import list one (1870). Status belongs on the System page. |
| Quality profiles | Global rules: "Download sources" section (`SettingsPage:419`). Per series: a new `EditModal` row, plus `updateManga` in `api.ts:400` and `UpdateMangaRequest` in the backend. |
| Discovery | A route in `parseRoute` (`components.tsx:491`), a lazy page in `PageRouter`, and cards from `Cover`, `StatusPill` and `Pagination`. |

For any new setting: add it to the backend settings store, then `SECTIONS`, the Italian catalogue and `docs/configuration.md`.

## 8. Safe first extraction

Move the description renderer (`SeriesPage:2805-2844`: `DESCRIPTION_INLINE`, `renderInline`, `renderDescription`) to `components/Description.tsx`. It is pure and has one caller, `SeriesPage:711`. No test covers it today: add one for paragraphs, bold text and http(s) links before moving it.

Next, move `SeriesPackSearchPanel` with `torrentStatusPill` (1603-1919). It owns its state and has one caller (`SeriesPage:870`). `SeriesPage.pack-search.test.tsx` covers it; update its import.

Leave `EditModal` until later: `SeriesPage.edition.test.tsx` and `AssembleBooksDialog.test.tsx` both import it from the page.
