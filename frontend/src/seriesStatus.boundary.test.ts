import { expect, it } from "vitest";

import { needsBoundaryMap } from "./seriesStatus";
import type { BoundaryMapReport, SeriesUnits } from "./types";

const lookup = (outcomes: BoundaryMapReport["outcomes"]): BoundaryMapReport => ({ policy: 1, source: null, outcomes, checked_at: "2026-12-25T00:00:00Z" });
const units = (level: string, downloaded: boolean, owned = false) => ({
  map_confidence: { level, estimated_books: 0, sources: [], hint_sources: [] },
  books: [{ owned, downloaded_chapter_count: owned ? 3 : 0 }],
  unassigned_chapters: [{ downloaded }],
}) as unknown as SeriesUnits;
const nothing = lookup({ viz: "none", wikipedia: "none", mangadex: "skipped" });

it("asks for a map only when no source has one and chapters wait on disk", () => {
  expect(needsBoundaryMap(units("none", true), nothing)).toBe(true);
  expect(needsBoundaryMap(units("estimated", true), nothing)).toBe(true);
  // Every book is there, or nothing is on disk yet.
  expect(needsBoundaryMap(units("none", false, true), nothing)).toBe(false);
  expect(needsBoundaryMap(units("none", false), nothing)).toBe(false);
  // Not looked up yet, a source that did not answer, or one that found something.
  expect(needsBoundaryMap(units("none", true), undefined)).toBe(false);
  expect(needsBoundaryMap(units("none", true), lookup({ viz: "error", wikipedia: "none" }))).toBe(false);
  expect(needsBoundaryMap(units("none", true), lookup({ viz: "none", wikipedia: "hint" }))).toBe(false);
  expect(needsBoundaryMap(units("exact", true), nothing)).toBe(false);
  expect(needsBoundaryMap(units("partial", true), nothing)).toBe(false);
});
