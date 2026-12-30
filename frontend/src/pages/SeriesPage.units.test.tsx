import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import payloads from "../apiPayloads.json";
import { AppContext } from "../components";
import type { Chapter, Manga, SeriesUnits } from "../types";
import SeriesPage, { FileDeleteModal } from "./SeriesPage";

const release = { id: "chapter-file-one", chapter: "1", volume: "1", language: "en", title: "Example chapter", library_path: "/srv/library/example/chapter-1.cbz" } as Chapter;
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("does not show a second book count for a continuing chapter series", async () => {
  vi.spyOn(api, "seriesUnits").mockResolvedValue({ manga_id: "example", mode: "flat", series_unit: "chapters", form: "chapters", edition_book_count: null, expected_book_count: 4, warning: null, hints: [], books: [], unassigned_chapters: [] });
  vi.spyOn(api, "manga").mockResolvedValue({
    id: "example", title: "Example", status: "ongoing", authors: [], description: "", preferred_language: "en", provider: "local", chapter_count: 2, downloaded_count: 1, chapters: [], monitored: true, monitor_mode: "all", available_languages: ["en"], book_total_count: 4,
    library_count: { unit: "chapter", available_count: 2, downloaded_count: 1, expected_count: 2, total_count: 2, missing_count: 1, reference_kind: "available", latest_chapter: "2" },
  } as unknown as Manga);
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "readerLink").mockRejectedValue(new Error("Unavailable"));
  const context = { health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) };
  render(<AppContext.Provider value={context}><SeriesPage id="example" /></AppContext.Provider>);
  await screen.findByRole("heading", { name: "Example" });
  expect(screen.getByText("1 / 2 chapters")).toBeTruthy();
  expect(screen.queryByText("4 books")).toBeNull();
});

it("shows the scoped files and requires confirmation before retiring duplicates", () => {
  const confirm = vi.fn();
  render(<FileDeleteModal target={{ kind: "duplicates", volume: "1", chapters: [release] }} busy={false} onClose={vi.fn()} onConfirm={confirm} />);
  expect(screen.getByText("/srv/library/example/chapter-1.cbz")).toBeTruthy();
  expect(screen.getByText("File ID: chapter-file-one")).toBeTruthy();
  const submit = screen.getByRole("button", { name: "Move to recycle bin" }) as HTMLButtonElement;
  expect(submit.disabled).toBe(true);
  fireEvent.click(submit);
  expect(confirm).not.toHaveBeenCalled();
  fireEvent.click(screen.getByLabelText("I reviewed these files and confirm moving them to the recycle bin"));
  fireEvent.click(submit);
  expect(confirm).toHaveBeenCalledOnce();
  expect(screen.getByText(/configured retention period before automatic cleanup/)).toBeTruthy();
});

it("retains the existing permanent confirmation and full file list for volume deletion", () => {
  render(<FileDeleteModal target={{ kind: "volume", volume: "1", language: "en", chapters: [release] }} busy={false} onClose={vi.fn()} onConfirm={vi.fn()} />);
  expect(screen.getByRole("button", { name: "Delete files" }).hasAttribute("disabled")).toBe(true);
  expect(screen.getByLabelText("I understand and confirm this permanent file deletion")).toBeTruthy();
  expect(screen.getByText("File ID: chapter-file-one")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Move to recycle bin" })).toBeNull();
});

it("previews a specific book and sends only reviewed IDs with recycle enabled", async () => {
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ chapters: [release], count: 1 }), { status: 200 }));
  vi.stubGlobal("fetch", fetcher);
  await api.duplicateFiles("series/one", "1.5");
  const previewUrl = new URL(fetcher.mock.calls[0][0], "https://tankarr.example");
  expect(previewUrl.pathname).toBe("/api/manga/series%2Fone/duplicates");
  expect(previewUrl.searchParams.get("volume")).toBe("1.5");
  fetcher.mockResolvedValue(new Response(JSON.stringify({ files_retired: 2 }), { status: 200 }));
  await api.retireBookDuplicates("series/one", "1.5", ["file-one", "file-two"]);
  const [path, options] = fetcher.mock.calls[1];
  const url = new URL(path, "https://tankarr.example");
  expect(url.searchParams.get("volume")).toBe("1.5");
  expect(url.searchParams.get("recycle")).toBe("true");
  expect(url.searchParams.getAll("expected_chapter_id")).toEqual(["file-one", "file-two"]);
  expect(options.method).toBe("DELETE");
});

it("ignores a late units response after navigating to another series", async () => {
  let oldResponse!: (value: SeriesUnits) => void;
  const oldUnits = new Promise<SeriesUnits>((resolve) => { oldResponse = resolve; });
  const unitData = (id: string, warning: string): SeriesUnits => ({ manga_id: id, mode: "flat", series_unit: "chapters", edition_book_count: null, expected_book_count: null, warning, hints: [], books: [], unassigned_chapters: [] });
  vi.spyOn(api, "seriesUnits").mockImplementation((id) => id === "old" ? oldUnits : Promise.resolve(unitData(id, "New series boundaries")));
  vi.spyOn(api, "manga").mockImplementation(async (id) => ({ id, title: `Series ${id}`, authors: [], description: "", preferred_language: "en", provider: "local", chapter_count: 0, downloaded_count: 0, chapters: [], monitored: true, monitor_mode: "all", available_languages: ["en"] } as unknown as Manga));
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "readerLink").mockRejectedValue(new Error("Unavailable"));
  const context = { health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) };
  const page = (id: string) => <AppContext.Provider value={context}><SeriesPage id={id} /></AppContext.Provider>;
  const view = render(page("old"));
  // The header must become usable before the slower book grouping responds.
  expect(await screen.findByRole("heading", { name: "Series old" })).toBeTruthy();
  view.rerender(page("new"));
  await screen.findByText(/New series boundaries/);
  await act(async () => { oldResponse(unitData("old", "Old series boundaries")); await oldUnits; });
  expect(screen.getByRole("heading", { name: "Series new" })).toBeTruthy();
  expect(screen.queryByText(/Old series boundaries/)).toBeNull();
});

it("reports the actual book search outcome instead of a generic success", async () => {
  const units: SeriesUnits = {
    manga_id: "example", mode: "flat", series_unit: "volumes", edition_book_count: 1, expected_book_count: 1,
    warning: null, hints: [], unassigned_chapters: [], books: [{ key: "volume:1", volume: "1", expected: true, owned: false, monitored: true, ignored: false, volume_monitor_state: "automatic", status: "missing", pages: null, files: [], open_release_id: null, suspect: false, retirement_note: null, exact: false, chapter_range: null, chapters: [], chapter_count: 0, downloaded_chapter_count: 0, missing_chapter_count: 0, duplicate_file_count: 0, duplicate_release_ids: [], covered_by_chapters: false, can_assemble: false, collapsed: false }],
  };
  vi.spyOn(api, "seriesUnits").mockResolvedValue(units);
  vi.spyOn(api, "manga").mockResolvedValue({ id: "example", title: "Example", authors: [], description: "", preferred_language: "en", provider: "local", chapter_count: 0, downloaded_count: 0, chapters: [], monitored: true, monitor_mode: "all", available_languages: ["en"] } as unknown as Manga);
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "readerLink").mockRejectedValue(new Error("Unavailable"));
  vi.spyOn(api, "automaticSearchChapter").mockResolvedValue({ manga_id: "example", chapter: null, volume: "1", state: "no_match", queued: 0, grabbed: 0, message: "No matching releases found.", errors: [] });
  const context = { health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) };
  render(<AppContext.Provider value={context}><SeriesPage id="example" /></AppContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Automatically search book 1" }));
  await waitFor(() => expect(context.notify).toHaveBeenCalledWith("info", "No matching releases found."));
  expect(api.automaticSearchChapter).toHaveBeenCalledWith("example", null, "1");
});

it("names the monitor button of each chapter and tells whether it is on", async () => {
  const chapter = { chapter: "12", volume: null, releases: [release], monitored: true, downloaded: false, missing: true, ignored: false } as unknown as SeriesUnits["unassigned_chapters"][number];
  vi.spyOn(api, "seriesUnits").mockResolvedValue({ manga_id: "example", mode: "flat", series_unit: "chapters", form: "chapters", edition_book_count: null, expected_book_count: null, warning: null, hints: [], books: [], unassigned_chapters: [chapter] });
  vi.spyOn(api, "manga").mockResolvedValue({ id: "example", title: "Example", authors: [], description: "", preferred_language: "en", provider: "local", chapter_count: 1, downloaded_count: 0, chapters: [{ ...release, chapter: "12" }], monitored: true, monitor_mode: "all", available_languages: ["en"] } as unknown as Manga);
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "readerLink").mockRejectedValue(new Error("Unavailable"));
  const context = { health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) };
  render(<AppContext.Provider value={context}><SeriesPage id="example" /></AppContext.Provider>);
  const button = await screen.findByRole("button", { name: "Monitor Chapter 12" });
  expect(button.getAttribute("aria-pressed")).toBe("true");
});

it("opens the series audit only from its explicit action", async () => {
  vi.spyOn(api, "seriesUnits").mockResolvedValue({ manga_id: "example", mode: "flat", series_unit: "chapters", edition_book_count: null, expected_book_count: null, warning: null, hints: [], books: [], unassigned_chapters: [] });
  vi.spyOn(api, "manga").mockResolvedValue({ id: "example", title: "Example", authors: [], description: "", preferred_language: "en", provider: "local", chapter_count: 0, downloaded_count: 0, chapters: [], monitored: true, monitor_mode: "all", available_languages: ["en"] } as unknown as Manga);
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "readerLink").mockRejectedValue(new Error("Unavailable"));
  vi.spyOn(api, "seriesAudit").mockResolvedValue({ manga_id: "example", revision: "a".repeat(64), files: [], sources: [] });
  const context = { health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) };
  render(<AppContext.Provider value={context}><SeriesPage id="example" /></AppContext.Provider>);
  const action = await screen.findByRole("button", { name: "Audit files" });
  expect(api.seriesAudit).not.toHaveBeenCalled();
  fireEvent.click(action);
  await screen.findByRole("dialog", { name: "Audit files · Example" });
  expect(await screen.findByText("No downloaded files to audit.")).toBeTruthy();
  expect(api.seriesAudit).toHaveBeenCalledWith("example", expect.any(AbortSignal));
});


it("shows the bookmarked book and page, and refreshes after returning from another tab", async () => {
  vi.spyOn(api, "seriesUnits").mockResolvedValue({ manga_id: "example", mode: "flat", series_unit: "chapters", edition_book_count: null, expected_book_count: null, warning: null, hints: [], books: [], unassigned_chapters: [] });
  vi.spyOn(api, "manga").mockResolvedValue({ id: "example", title: "Example", authors: [], description: "", preferred_language: "en", provider: "local", chapter_count: 1, downloaded_count: 1, chapters: [], monitored: true, monitor_mode: "all", available_languages: ["en"] } as unknown as Manga);
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  const link = { reader: "tankarr" as const, configured: true, available: true, url: "#/reader/book-1", bookmark: null };
  const reader = vi.spyOn(api, "readerLink").mockResolvedValue(link);
  const context = { health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) };
  const page = <AppContext.Provider value={context}><SeriesPage id="example" /></AppContext.Provider>;
  const view = render(page);
  await screen.findByText("No bookmark saved · use Save bookmark in the reader");
  const read = screen.getByRole("link", { name: "Read" });
  expect(read.getAttribute("target")).toBe("_blank");
  expect(read.getAttribute("rel")).toBe("noreferrer");
  expect(screen.queryByRole("link", { name: "Continue reading" })).toBeNull();
  reader.mockResolvedValue({ ...link, bookmark: { chapter_id: "book-2", label: "Volume 2", page_index: 41, url: "#/reader/book-2?page=42" } });
  fireEvent.focus(window);
  const resume = await screen.findByRole("link", { name: "Continue reading" });
  expect(resume.getAttribute("href")).toBe("#/reader/book-2?page=42");
  expect(resume.getAttribute("target")).toBe("_blank");
  expect(resume.getAttribute("rel")).toBe("noreferrer");
  expect(screen.getByText("Volume 2 · page 42")).toBeTruthy();
  view.unmount();
  render(page);
  expect((await screen.findByRole("link", { name: "Continue reading" })).getAttribute("href")).toBe("#/reader/book-2?page=42");
});

/** The page with the replies the API really sends (see apiPayloads.test.ts). */
function recordedSeries(form: SeriesUnits["form"] = "chapters") {
  vi.spyOn(api, "manga").mockResolvedValue(payloads.series as unknown as Manga);
  vi.spyOn(api, "seriesUnits").mockResolvedValue({ ...payloads.units, form } as unknown as SeriesUnits);
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "readerLink").mockRejectedValue(new Error("Unavailable"));
  const context = { health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) };
  render(<AppContext.Provider value={context}><SeriesPage id="example" /></AppContext.Provider>);
  return context;
}

it("lists the files of a book for deletion although the series payload has no chapters", async () => {
  recordedSeries("volumes");
  vi.spyOn(api, "chapterFiles").mockResolvedValue(payloads.chapterFiles as unknown as Chapter[]);
  const remove = vi.spyOn(api, "deleteVolumeFiles").mockRejectedValue(new Error("Stop here"));
  fireEvent.click(await screen.findByLabelText("Delete files for book 1"));
  await screen.findByRole("dialog", { name: "Delete volume 1 files" });
  fireEvent.click(screen.getByLabelText("I understand and confirm this permanent file deletion"));
  fireEvent.click(screen.getByRole("button", { name: "Delete files" }));
  await waitFor(() => expect(remove).toHaveBeenCalledWith("example", "1", "en", 1, ["example-book"]));
});

it("shows a degraded chapter file as degraded, not as downloaded", async () => {
  recordedSeries();
  expect(await screen.findByText("Degraded pages")).toBeTruthy();
});

it("refreshes the metadata even when the download sources fail", async () => {
  const context = recordedSeries();
  vi.spyOn(api, "refreshManga").mockRejectedValue(new Error("Source offline"));
  const metadata = vi.spyOn(api, "refreshMetadata").mockRejectedValue(new Error("Catalogue offline"));
  const refresh = await screen.findByRole("button", { name: "Refresh" });
  expect(refresh.title).toContain("New chapters of a monitored series are queued for download.");
  fireEvent.click(refresh);
  await waitFor(() => expect(context.notify).toHaveBeenCalledWith("error", "Error: Source offline"));
  expect(metadata).toHaveBeenCalledWith("example");
});

it("orders the actions, keeps the rare ones under More and explains the total and the pause", async () => {
  vi.spyOn(api, "seriesUnits").mockResolvedValue({ manga_id: "example", mode: "flat", series_unit: "volumes", edition_book_count: null, expected_book_count: 34, warning: null, hints: [], books: [], unassigned_chapters: [] });
  vi.spyOn(api, "manga").mockResolvedValue({
    id: "example", title: "Example", authors: [], description: "", preferred_language: "en", provider: "local", chapter_count: 0, downloaded_count: 0, chapters: [], monitored: true, monitor_mode: "all", available_languages: ["en"], status_override: "ended",
    metadata: { managed_edition: { publisher: "VIZ", volume_count: 34 } },
    library_count: { unit: "volume", available_count: 0, downloaded_count: 3, expected_count: 34, total_count: 34, missing_count: 31, indexed_missing_count: 0, unindexed_missing_count: 0, source: "VIZ edition" },
  } as unknown as Manga);
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "readerLink").mockResolvedValue({ reader: "tankarr", available: true, url: "#/reader/book-1", books: [], bookmark: null } as unknown as Awaited<ReturnType<typeof api.readerLink>>);
  const context = { health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) };
  const { container } = render(<AppContext.Provider value={context}><SeriesPage id="example" /></AppContext.Provider>);
  expect(await screen.findByText(/3 \/ 34 volumes · VIZ English edition/)).toBeTruthy();
  expect(screen.getByTestId("automatic-search-notice").textContent).toContain("set to Ended by hand");
  await screen.findByRole("link", { name: "Read" });
  const texts = (selector: string) => [...container.querySelectorAll(selector)].map((element) => element.textContent?.trim());
  expect(texts(".series-toolbar .btn")).toEqual(["Read", "Search Missing", "Edit", "More"]);
  expect(texts(".series-toolbar .row-menu-item")).toEqual(["Series Pack Search", "Audit files", "Set book boundaries", "Delete"]);
});

it.each([
  [false, "Issues", "Issue #1", "11 / 13 issues", "ongoing"],
  [false, "Issues", "Issue #1", "11 / 13 issues", "completed"],
  [true, "Books", "Book 1", "11 / 13 books", "completed"],
] as const)("has no word about chapters on a comic page (collected: %s, %s, %s, %s, %s)", async (collected, heading, item, count, status) => {
  const chapter = (number: string, downloaded: boolean) => ({
    key: `chapter:${number}`, chapter: number, volume: null, downloaded, monitored: true, ignored: false, open_release_id: downloaded ? `r${number}` : null,
    releases: [{ id: `r${number}`, chapter: number, volume: null, language: "en", title: "", downloaded, provider: "local", groups: [], library_path: downloaded ? `/path/to/${number}.cbz` : null }],
  });
  vi.spyOn(api, "seriesUnits").mockResolvedValue({
    manga_id: "example", mode: "flat", series_unit: "chapters", form: "chapters", edition_book_count: null, expected_book_count: null, warning: null, hints: [], books: [],
    catalogue_chapter_count: 13, unassigned_chapters: [chapter("1", true), chapter("2", false)],
  } as unknown as SeriesUnits);
  vi.spyOn(api, "manga").mockResolvedValue({
    id: "example", title: "Example", status, authors: [], description: "", preferred_language: "en", provider: "local", chapter_count: 13, downloaded_count: 11, chapters: [], monitored: false, monitor_mode: "none", available_languages: ["en"], book_total_count: null, category: "comic",
    metadata: { content_kind: "comic", collected, authors: [], genres: [], tags: [], alternate_titles: [] },
    library_count: { unit: "chapter", available_count: 12, downloaded_count: 11, expected_count: 13, total_count: 13, missing_count: 2, unindexed_missing_count: 1, indexed_missing_count: 1, reference_kind: "official", latest_chapter: "13" },
  } as unknown as Manga);
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "readerLink").mockRejectedValue(new Error("Unavailable"));
  const context = { health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) };
  render(<AppContext.Provider value={context}><SeriesPage id="example" /></AppContext.Provider>);
  await screen.findByRole("heading", { name: heading });
  expect(screen.getByText(count)).toBeTruthy();
  expect(screen.getAllByText(item).length).toBeGreaterThan(0);
  const said = () => [document.body.textContent ?? "", ...[...document.querySelectorAll("*")].flatMap((node) =>
    ["title", "aria-label", "placeholder", "data-label"].map((name) => node.getAttribute(name) ?? ""))]
    .flatMap((text) => text.match(/.{0,60}chapter.{0,40}/gi) ?? []);
  expect(said()).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  expect(await screen.findByRole("dialog")).toBeTruthy();
  expect(said()).toEqual([]);
});
