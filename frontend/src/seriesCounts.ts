import type { LibraryCountSummary, Manga } from "./types";

/** A series' counts. Its own module: the app shell needs only this, not
 * the status texts, in its start-up bundle. */
export function seriesCounts(manga: Manga): LibraryCountSummary {
  const available = Math.max(0, manga.chapter_count);
  const downloaded = Math.max(0, manga.downloaded_count);
  return (
    manga.library_count ?? {
      unit: "chapter",
      available_count: available,
      downloaded_count: downloaded,
      expected_count: null,
      total_count: available,
      missing_count: Math.max(0, available - downloaded),
      indexed_missing_count: Math.max(0, available - downloaded),
      unindexed_missing_count: 0,
      source: null,
      metadata_field: "chapter_count",
      count_conflict: false,
      catalogue_expected_count: null,
      catalogue_source: null,
      segmentation_differs: false,
      count_note: null,
    }
  );
}
