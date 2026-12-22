# Code map: machine translation runner (fec3f23)

Covers `contrib/translate_archive.py` (TA, 3634 lines), `contrib/vision_balloon.py` (VB, 950 lines) and their callers.

## 1. Purpose
TA translates one CBZ with the manga-image-translator engine ("the engine"). It checks every page and writes a new CBZ with a receipt, `translation.json`. VB asks a vision model for balloon boxes and letters the translated text inside them.

Not here: job queue, retries, publishing and library import (`tankarr/translation.py`); engine installation (`contrib/mit_worker.py`); HTTP processor protocol (`contrib/translation_processor.py`).

## 2. Regions

### translate_archive.py
| Lines | Main names | What it does |
| --- | --- | --- |
| 1-126 | `LANGUAGES`, `source_language_sample`, `detect_source_language` | Imports, language table, whole-book source language check |
| 127-289 | `source_lines`, `looks_like_dialogue`, `region_reads_as_dialogue` | Limits, `FALLBACK_OCR`, dialogue versus sound effects |
| 290-396 | `reading_matches_pages`, `region_confirmations` | Compares engine text with an independent reader |
| 397-559 | `orientation_decision`, `printed_target_kept` | Text orientation proof; only tests call it |
| 560-585 | `reader_source_pages` | Reads all original pages again with the optional reader |
| 586-872 | `vocative_splits`, `checkpoint_evidence_lines`, `verify_romanized_vocatives` | Names called with a romanized honorific |
| 873-955 | `uncovered_lines`, `uncovered_notes`, `strip_stray_japanese` | Notes on unread lines; removes isolated Japanese characters |
| 956-995 | `joined_words`, `join_broken_words` | Rejoins hyphenated words before sending |
| 996-1127 | `series_glossary`, `normalise_variants`, `install_glossary` | Per-series glossary and prompt patch |
| 1128-1213 | `japanese_columns`, `install_japanese_prompt` | Japanese prompt and column breaks |
| 1214-1314 | `translate_lost` | Asks again for each line the engine lost |
| 1315-1508 | `verify_existing_english`, `verify_existing_identifiers` | Proves that copied English or a code may stay |
| 1509-1575 | `original_name_candidates`, `name_source_lines` | Finds printed names and their OCR lines |
| 1576-1893 | `independent_latin_reading`, `run_reader`, `second_reading`, `confirmed_reading` | Second reading by engine OCR or an external program |
| 1894-2051 | `verify_original_names` | Decides whether a printed Latin name may stay |
| 2052-2101 | `ordered_pairs`, `refused_pages`, exceptions | Text order, review message, failure classes |
| 2102-2198 | `normalised`, `is_meta_answer`, `numbered_texts`, `unproven_answer` | Reads and judges numbered model answers |
| 2199-2370 | `ProviderTrace` | Watches HTTP traffic: sent, answered, lost |
| 2371-2442 | `redacted_excerpt`, `record_rejection`, `digest` | Rejection log and file hash |
| 2443-2547 | `transient_error`, `vision_reachable`, `provider_unavailable_reason` | Retryable or not; provider probe |
| 2548-2672 | `natural_key`, `literal_address`, `translate_around_addresses` | Page order; web addresses stay unchanged |
| 2673-2698 | `region_counts` | Counts translated and untranslated regions |
| 2699-2732 | `provider_headers`, `provider_client`, `provider_session` | Shared HTTP client for the runner's own requests |
| 2733-2842 | `checkpoint_identity`, `load_checkpoint`, `save_checkpoint` | Page checkpoints |
| 2843-2903 | `translate` | Entry point: source hash, log redaction, environment |
| 2904-3034 | `_translate_pages` setup, `ArchiveTranslator` | Engine configuration and overrides, patches |
| 3035-3417 | `read_page` | Translates and checks one page |
| 3418-3437 | `read_with_fallback` | Second try with `FALLBACK_OCR` |
| 3438-3549 | page loop, receipt, cleanup | Resume, deferred pages, language checks, output |
| 3550-3634 | `write_failure_receipt`, `configure_engine_threads`, `main` | Command line and exit codes |

### vision_balloon.py
| Lines | Main names | What it does |
| --- | --- | --- |
| 1-87 | `GEOMETRY_FORMAT`, `intersection`, `parse_boxes` | Request schema, box parsing |
| 88-189 | `analyze_page` | Vision requests; may correct OCR text |
| 190-319 | `find_sound_effects`, `draw_sound_effects` | Optional sound effects, off by default |
| 320-427 | `fit_strip`, `fit_mask` | Fits lettering in a strip or a balloon mask |
| 428-526 | `dark_palette_masks`, `vision_palette_masks`, `supported_balloon_boxes` | Candidate shapes by colour |
| 527-709 | `mask_coverage`, `merge_balloon_fragments`, `foreign_ink` | Merges shapes, detects artwork in them |
| 710-950 | `render_guided` | Assigns regions, erases, letters, falls back |

## 3. Main flows

**A. Job to runner, `mit` backend**
1. `TranslationManager.tick` takes at most two active jobs (`tankarr/translation.py`).
2. `_process_worker` (`tankarr/translation.py:762`) builds the request and paths.
3. `run_worker` (`tankarr/translation_worker.py`) sends JSON on stdin. Exit 75 becomes `WorkerUnavailable`, 76 `WorkerReviewRequired`; other non-zero codes fail the job. `_run_attempt` decides which failures wait and which stop.
4. `contrib/mit_worker.py:86` prepares the engine and starts TA.
5. `_publish` (`tankarr/translation.py:894`) checks the receipt and imports the archive.

The `auto` backend with a processor URL reaches the same runner through `contrib/translation_processor.py:692`. A `hook` may start any program.

**B. One archive**
1. `translate` (TA:2844) checks the source hash and exports provider settings.
2. `_translate_pages` (TA:2905) builds the configuration, identity and patches.
3. `load_checkpoint` (TA:2762) returns a saved page, or `read_with_fallback` (TA:3419) reads it.
4. A `SuspectPage` is deferred; later pages continue. The sixth consecutive refusal stops the job.
5. Any deferred page prevents output. Otherwise language checks run and the receipt is written.

**C. One page, `read_page` (TA:3036)**
1. Reset the trace and run the engine.
2. Set aside answers that are notes, not translations.
3. If no regions remain, require proof that the page has no dialogue.
4. Check copied text: English, identifiers, names, then vocatives.
5. Recover lost lines with `translate_lost` (TA:1235).
6. Refuse the page if `region_counts` (TA:2674) finds an untranslated region. After a recovery the engine letters the page again with the finished regions (`ArchiveTranslator.redraw`), without provider requests.
7. Build page data, refuse credentials in it, return the PNG.

**D. Guided lettering**
1. `_run_text_translation` (TA:2962) calls `analyze_page` (VB:89): compact boxes first, full prompt second.
2. No usable answer raises `InvalidBalloonGeometry`, which becomes `SuspectGeometry`.
3. `render_guided` (VB:711) finds shapes, groups regions, and rejects shapes that contain artwork.
4. `fit_mask` (VB:350) lays out the text. Regions that do not fit go to the engine renderer.

## 4. State and locks
There are no locks or database tables. One process runs one archive, one page at a time.

| State | Owner | Also touched by |
| --- | --- | --- |
| Engine prompt methods and DeepSeek template | TA install functions | Restored in reverse order at the end |
| `httpx` client `send` methods | `ProviderTrace.install` | Every HTTP call in the process, including VB |
| Log record factory, provider environment variables | `translate` | Engine at import |
| `GLOSSARY_NOTE`, `JAPANESE_ACTIVE`, `COLUMN_TEXT` | Prompt functions | Prompt assembly |
| `FALLBACK_OCR` | None by default | A custom launcher may set it |
| Checkpoint directory | `save_checkpoint` | Vocative evidence reads it; caller chooses the path |
| `<output>.failure.json` | `main` | The HTTP processor reads it; `mit_worker.py` flow does not |

## 5. Rules that must hold
| Rule | Enforced | Test |
| --- | --- | --- |
| Source bytes match the request | TA:2844, `_publish` | `test_translation.py::test_bad_translation_never_enters_library` |
| A checkpoint matches hash, identity and image size | TA:2762 | `test_translation_resume_performance.py::test_catalog_preserves_integrity_checks` |
| A rendering change raises `rendering_version` (TA:2743) | By hand | None found |
| No untranslated region is saved | TA:3301, TA:2762 | `test_invalid_region_deferred.py` |
| An empty page with 3 or more source lines needs proof | TA:3085-3124, TA:2762 | `test_translation_processor.py::test_an_http_200_is_not_proof_that_a_page_had_no_dialogue` |
| A deferred page prevents output | TA:3475 | `test_invalid_region_deferred.py::test_a_book_that_keeps_an_invalid_page_is_never_finished` |
| Credentials never enter page data | TA:3408 | `test_invalid_region_deferred.py::test_a_credential_in_the_page_stays_a_hard_error` |
| Receipt matches job, models and page count | `_publish` | `test_translation.py::test_receipt_checked_and_machine_provenance_published` |

## 6. Traps
- Exit 76 means that pages need review and must never be retried automatically. Workers from before this code exit 75 for it; only the failure file tells them apart.
- The PNG is rendered before stray-character removal. That step changes `page.json`, not the image.
- `ProviderTrace` compares normalised text. A text change made only at prompt assembly can look like a lost region.
- `ProviderTrace` filters by hostname only. Wrap the runner's own requests in `trace.muted()`.
- The `verify_*` prompts assume an English target; `LANGUAGES` allows more.
- `verify_*` functions make paid requests.
- `analyze_page` can replace OCR text before translation.
- `fit_mask` and `fit_strip` return None when no font has every character, or the script has no spaces; the engine then letters the region.
- Patch order matters: later installs wrap earlier ones.

## 8. Safe first extraction
Move the web-address helpers, TA:2556-2671 (`is_bare_web_address`, `is_web_address`, `literal_address`, `needs_provider`, `translate_around_addresses`, constants), to a new module. They use only the standard library and hold no state.

- Callers: `region_counts` (TA:2681), `_dispatch_with_context` (TA:2992), `read_page` (TA:3085, 3136).
- Tests: `test_translation_literal_addresses.py`, `test_web_address_regions.py`, `test_invalid_region_deferred.py`. They load TA by path, so keep the names importable from TA.
- Ship it: add the file to `Dockerfile:68` and to the runtime fingerprint list at `translation_processor.py:142`, or a change to it will not change the fingerprint. TA runs as a script and as a package module; copy the two-way import used for VB (TA:2964).
