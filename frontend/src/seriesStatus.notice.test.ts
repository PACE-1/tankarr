import { expect, it } from "vitest";
import { automaticSearchNotice, expectedCountSource } from "./seriesStatus";
import type { LibraryCountSummary, Manga } from "./types";

const total = (source: string | null, extra: Partial<LibraryCountSummary> = {}) => expectedCountSource({
  metadata: { managed_edition: { publisher: "VIZ", volume_count: 34, complete: true } },
  library_count: { unit: "volume", expected_count: 34, total_count: 34, downloaded_count: 3, source, ...extra },
} as unknown as Manga);

it("says who counted the books", () => {
  expect(total("VIZ edition")).toBe("VIZ English edition");
  expect(total("consensus:mangabaka,anilist")).toBe("MangaBaka, AniList");
  expect(total("manual edition override")).toBe("set by you");
  expect(total("a new source")).toBe("a new source");
});

it("names no source for a total nobody stated", () => {
  expect(total(null)).toBeNull();
  expect(total("available sources")).toBeNull();
  expect(total("mangabaka", { expected_count: null })).toBeNull();
});

it("says when a series is not searched by itself, and why", () => {
  const notice = (values: Partial<Manga>) => automaticSearchNotice({ monitor_mode: "all", ...values } as Manga);
  expect(notice({})).toBeNull();
  expect(notice({ status_override: "continuing" })).toBeNull();
  expect(notice({ status_override: "ended" })).toMatch(/set to Ended by hand/);
  expect(notice({ library_status_override: "up_to_date" })).toMatch(/set to Up to date by hand/);
  expect(notice({ monitor_mode: "none" })).toMatch(/monitoring is Manual/);
  expect(notice({ monitor_mode: "on_completion" })).toMatch(/when the work is completed/);
});
