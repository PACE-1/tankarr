# Code map: unit, book map and Wanted (fec3f23)

`series_unit.py` picks books or chapters and cleans source numbering. `chapter_mapping.py` turns releases, catalogue and map into slots. `series_units.py` groups slots by book for the page. All three only compute; only `load_series_units(sync=True)` writes.

| File, lines | What it does |
| --- | --- |
| series_unit 1-126 | Release type tests; unit context supplied by the app |
| 128-411 | `coverage_for_units`, `resolve_series_unit` |
| 413-708 | Duplicates, split parts, extras, unconfirmed numbers, prologue, catalogue limit |
| 710-827 | `select_releases`, `unit_coverage` |
| chapter_mapping 1-168 | Documented extras, label normalising |
| 169-294 | `suspect_volume_reasons`: owned books that prove nothing |
| 296-662 | Release keys; which decimals are real chapters |
| 664-852 | `_slot`, edition helpers |
| 854-2032 | `build_chapter_index` |
| series_units 1-114 | Row helpers |
| 116-867 | `build_series_units` |
| 870-954 | Load one database snapshot, apply form, optional sync |

## Unit (`series_unit.py:217`), first match wins
1. Manual override.
2. Ended work whose form is books: volumes.
3. Webtoon: chapters.
4. Running or paused: chapters, unless only books are offered.
5. Otherwise: confirmed book total, files owned, short work, completeness, coverage, global preference.

"Offered" counts whole chapter numbers only.

## Book map
1. `chapter_map.py` keeps the strongest source: operator, OCR, Wikipedia, VIZ, MangaDex.
2. Only `exact` entries assign chapters. Others are hints. An automatic map with missing chapters, or one that contradicts VIZ or the catalogue's chapter total, is a hint.
3. If the edition's book count differs from the catalogue's, the page keeps only operator and OCR entries (`series_units.py:146`).
4. Conflicting assignments leave a chapter without a book.

## Wanted (`chapter_mapping.py:854`)
1. Decide which decimals are chapters, then select releases of the unit.
2. Create slots: observed numbers, gaps, mapped chapters of owned books, or books up to the expected total.
3. Set the end: manual total, final chapter or catalogue total for ended works. Running works follow available releases.
4. Mark coverage. A trusted owned book covers its mapped chapters. A book is satisfied when all its mapped chapters are on disk.
5. Apply ignore and monitor overrides.
   `release_slots.VolumeGate` then takes out books that are not on sale yet in
   the managed language (`volume_releases` in the series metadata).
6. Missing means expected, not on disk, not covered, not "covered but unmapped". Ignored slots are counted apart.

Queueing uses this result with the numbering and candidate queries in `database.py` (4339-4438). Change both together.

## Rules
- Suspect books never retire chapter files (`COVERS_WANTED_ONLY`, 111): `test_suspect_book_keeps_ownership_but_never_covers_chapters_or_duplicates`.
- Totals never prove which book holds a chapter: `test_declared_edition_total_cannot_prove_chapter_coverage`.
- Hints cover nothing: `test_a_whole_owned_hint_span_never_covers_or_duplicates_any_chapter`.
- Files on disk stay visible past any limit: `test_a_file_on_disk_past_the_catalogue_total_is_kept`.

## Traps
- Pass `metadata` to `canonical_decimal_labels`, or official decimals are lost.
- `catalogue_only` rows are searchable but never Wanted.
- `official_chapter_labels` is the only catalogue list that opens Wanted slots
  past the newest release: chapters the publisher released in the series'
  language, for running or paused works followed by chapter. Counts and
  `latest_release_chapter` never do.
- `volume_scoped_numbering` always returns False.
- `series_unit.py` (acquisition) and `series_form.py` (page) can disagree.

## Where to add
Language-specific totals: `managed_volume_count` and step 3. Announced or released state: a field on `_slot` (702). Quality profiles: outside.
