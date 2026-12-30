import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppActionsContext } from "../components";
import type { WantedEntry } from "../types";
import WantedPage from "./WantedPage";

const english: WantedEntry = {
  manga: {
    id: "english",
    title: "English series",
    provider: "catalogue",
    source_name: null,
    cover_url: null,
    preferred_language: "en",
    monitor_mode: "all",
  },
  chapters: Array.from({ length: 21 }, (_, index) => ({
    id: `expected-${index + 1}`,
    volume: String(index + 1),
    chapter: null,
    title: `Expected volume ${index + 1}`,
    provider: "expected",
    source_name: null,
    publish_at: null,
  })),
  unmapped_expected_count: 0,
  expected_count: 21,
  expected_source: null,
};

const italian: WantedEntry = {
  ...english,
  manga: { ...english.manga, id: "italian", title: "Italian series", preferred_language: "it" },
  chapters: [],
  no_sources: true,
  expected_count: null,
};

afterEach(cleanup);

it("filters wanted rows by reading language before pagination and combines with the item filter", async () => {
  vi.spyOn(api, "wantedSnapshot").mockReturnValue(undefined);
  vi.spyOn(api, "wanted").mockResolvedValue([english, italian]);
  vi.spyOn(api, "monitorStatus").mockResolvedValue({
    enabled: false, interval_seconds: 0, running: false, last_cycle_at: null, last_cycle_error: null,
    wanted_search: { enabled: false, interval_seconds: 0, last_search_at: null, next_search_at: null, last_result: null },
  });
  render(
    <AppActionsContext.Provider value={{ notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <WantedPage />
    </AppActionsContext.Provider>,
  );

  const language = await screen.findByRole("combobox", { name: "Filter wanted items by language" });
  expect(screen.getByText("22 actionable rows")).toBeTruthy();
  expect(screen.getByRole("option", { name: "Language: Italiano" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(screen.getByRole("link", { name: "Italian series" })).toBeTruthy();

  fireEvent.change(language, { target: { value: "en" } });
  expect(screen.getByText("21 of 22 rows")).toBeTruthy();
  expect(screen.getByText("Expected volume 1")).toBeTruthy();
  expect(screen.queryByText("Expected volume 21")).toBeNull();

  fireEvent.change(language, { target: { value: "it" } });
  expect(screen.getByRole("link", { name: "Italian series" })).toBeTruthy();
  expect(screen.queryByRole("link", { name: "English series" })).toBeNull();

  fireEvent.change(screen.getByRole("combobox", { name: "Filter wanted items by type" }), { target: { value: "volume" } });
  expect(screen.getByText("No wanted items match this filter")).toBeTruthy();
  fireEvent.change(language, { target: { value: "" } });
  expect(screen.getByText("21 of 22 rows")).toBeTruthy();
});

const exhausted = { verdict: "exhausted", summary: "Nobody has it", channels: [] } as unknown as WantedEntry["recovery"];
function wanted(entry: WantedEntry) {
  const notify = vi.fn();
  vi.spyOn(api, "wantedSnapshot").mockReturnValue(undefined);
  vi.spyOn(api, "wanted").mockResolvedValue([entry]);
  vi.spyOn(api, "monitorStatus").mockRejectedValue(new Error("Unavailable"));
  render(
    <AppActionsContext.Provider value={{ notify, refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <WantedPage />
    </AppActionsContext.Provider>,
  );
  return notify;
}

it("says that a chapter no source lists stops the whole series, and asks first", async () => {
  wanted({
    ...english,
    chapters: [{ id: "expected-57", volume: null, chapter: "57", title: "", provider: "expected", source_name: null, publish_at: null, recovery: exhausted }],
  });
  const update = vi.spyOn(api, "updateManga").mockResolvedValue({} as never);
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  const stop = await screen.findByRole("button", { name: "Stop monitoring series English series" });
  expect(stop.textContent).toBe("Stop monitoring series");
  expect(screen.queryByRole("button", { name: /^Ignore/ })).toBeNull();
  fireEvent.click(stop);
  expect(confirm.mock.calls[0][0]).toContain("all future chapters");
  expect(update).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  fireEvent.click(stop);
  await waitFor(() => expect(update).toHaveBeenCalledWith("english", { monitor_mode: "none" }));
});

it("still ignores a single listed chapter without a confirmation", async () => {
  wanted({
    ...english,
    chapters: [{ id: "listed-57", volume: null, chapter: "57", title: "", provider: "mangadex", source_name: null, publish_at: null, recovery: exhausted }],
  });
  const confirm = vi.spyOn(window, "confirm");
  const ignore = vi.spyOn(api, "setChapterMonitored").mockResolvedValue({ chapter_id: "listed-57", releases_updated: 1 });
  fireEvent.click(await screen.findByRole("button", { name: "Ignore Chapter 57" }));
  await waitFor(() => expect(ignore).toHaveBeenCalledWith("english", "listed-57", false));
  expect(confirm).not.toHaveBeenCalled();
});

it("reports the sources that failed during a search", async () => {
  const notify = wanted(italian);
  vi.spyOn(api, "searchMissing").mockResolvedValue({
    manga_id: "italian", queued: 0, seen: 0, new: 0, sources: [],
    errors: [{ provider: "example", label: "Example source", error: "Timed out" }],
  });
  fireEvent.click(await screen.findByRole("button", { name: "Automatic Search for Italian series" }));
  await waitFor(() => expect(notify).toHaveBeenCalledWith("error", "Italian series: queued 0 chapters. 1 source failed: Example source: Timed out"));
});

it("shows one heading per series, whatever the order, and searches the whole series from it", async () => {
  const chapter = (id: string, number: string, title: string, publish_at: string) =>
    ({ id, volume: null, chapter: number, title, provider: "mangadex", source_name: null, publish_at });
  vi.spyOn(api, "wantedSnapshot").mockReturnValue(undefined);
  vi.spyOn(api, "monitorStatus").mockRejectedValue(new Error("Unavailable"));
  vi.spyOn(api, "wanted").mockResolvedValue([
    { ...english, chapters: [chapter("a1", "1", "Chapter 1", "2026-01-01T00:00:00Z"), chapter("a3", "3", "The storm", "2026-01-03T00:00:00Z")] },
    { ...italian, no_sources: false, chapters: [chapter("b2", "2", "", "2026-01-02T00:00:00Z")] },
  ]);
  render(
    <AppActionsContext.Provider value={{ notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <WantedPage />
    </AppActionsContext.Provider>,
  );
  fireEvent.change(await screen.findByRole("combobox", { name: "Sort wanted items" }), { target: { value: "published" } });
  const lines = [...document.querySelectorAll(".wanted-table tbody tr")].map((row) => row.querySelector("a, td")?.textContent);
  expect(lines).toEqual(["English series", "Chapter 3", "Chapter 1", "Italian series", "Chapter 2"]);
  // The number is not repeated as a title; a real title stays.
  expect(screen.getAllByText("Chapter 1")).toHaveLength(1);
  expect(screen.getByText("The storm")).toBeTruthy();

  const search = vi.spyOn(api, "searchMissing").mockResolvedValue({ manga_id: "english", queued: 2, seen: 2, new: 0, sources: [], errors: [] });
  fireEvent.click(screen.getByRole("button", { name: "Search all missing items of English series" }));
  await waitFor(() => expect(search).toHaveBeenCalledWith("english"));
});

it("shows a failed download as failed, with its reason", async () => {
  const failed = { verdict: "failed", summary: "the download failed: The archive is damaged", channels: [{ channel: "indexer_chapter", outcome: "grabbed", detail: "Series 004", at: "" }] } as unknown as WantedEntry["recovery"];
  wanted({
    ...english,
    chapters: [{ id: "expected-4", volume: null, chapter: "4", title: "", provider: "expected", source_name: null, publish_at: null, recovery: failed }],
  });
  const pill = await screen.findByText("Download failed");
  expect(pill.title).toContain("The archive is damaged");
});

it("calls the missing items of a comic issues", async () => {
  const item = { id: "expected-1", volume: null, chapter: "1", title: "Issue 1", provider: "expected", source_name: null, publish_at: null };
  wanted({ ...english, manga: { ...english.manga, is_comic: true }, chapters: [item] });
  expect(await screen.findByText("Issue #1")).toBeTruthy();
  expect(screen.queryByText("Chapter 1")).toBeNull();
  expect(screen.queryByText("Issue 1")).toBeNull();
});

it("counts issues, collected books and chapters apart", async () => {
  const item = (id: string) => ({ id, volume: null, chapter: "2", title: "", provider: "expected", source_name: null, publish_at: null });
  vi.spyOn(api, "wantedSnapshot").mockReturnValue(undefined);
  vi.spyOn(api, "monitorStatus").mockRejectedValue(new Error("Unavailable"));
  vi.spyOn(api, "wanted").mockResolvedValue([
    { ...english, chapters: [item("a")] },
    { ...english, manga: { ...english.manga, id: "comic", title: "Comic", is_comic: true }, chapters: [item("b")] },
    { ...english, manga: { ...english.manga, id: "books", title: "Books", is_comic: true, is_collected: true }, chapters: [item("c")] },
  ]);
  render(
    <AppActionsContext.Provider value={{ notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <WantedPage />
    </AppActionsContext.Provider>,
  );
  const type = await screen.findByRole("combobox", { name: "Filter wanted items by type" });
  expect([...type.querySelectorAll("option")].map((option) => option.textContent)).toEqual([
    "Item: All", "Item: Chapters (1)", "Item: Issues (1)", "Item: Books (1)",
  ]);
  fireEvent.change(type, { target: { value: "book" } });
  expect(screen.getByText("Book 2")).toBeTruthy();
  expect(screen.queryByText("Issue #2")).toBeNull();
});
