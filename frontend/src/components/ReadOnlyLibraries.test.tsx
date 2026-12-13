import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type {
  AdoptResult,
  AdoptedVolume,
  CatalogueMatchCandidate,
  Manga,
  ReadOnlyGroup,
  ReadOnlyJob,
  ReadOnlyLibraryRoot,
  ReadOnlyScan,
  SearchResponse,
  WorkGroup,
} from "../types";
import ReadOnlyLibraries from "./ReadOnlyLibraries";

const root: ReadOnlyLibraryRoot = {
  id: "root-1", path: "/path/to/comics", label: "comics", created_at: "", available: true, writable: false, volumes: 0,
};

const adoptResult: AdoptResult = {
  registered: 1, updated: 0, unchanged: 0, series: [], duplicates: [], unresolved: [], conflicts: [], errors: [],
};

function group(key: string, mapping: ReadOnlyGroup["mapping"], extra: Partial<ReadOnlyGroup> = {}): ReadOnlyGroup {
  return {
    key, title: key, authors: [], mapping, suggested_manga_id: null, suggested_title: null, candidates: [],
    books: [{ path: `${key}/${key} v01.cbz`, kind: "archive", format: "zip", size: 10, images: 3, unit: "volume", volume: "1", status: "new" }],
    duplicates: [], unresolved: [], ...extra,
  };
}

function preview(groups: ReadOnlyGroup[]): ReadOnlyScan {
  return {
    root, groups, unsupported: [{ path: "notes.epub", reason: "Unsupported format: .epub" }], missing: [],
    summary: { series: groups.length, volumes: groups.length, chapters: 0, new: groups.length, registered: 0, duplicates: 0, unresolved: 0, ambiguous: 1, unsupported: 1, missing: 0 },
  };
}

function job<Result>(kind: "scan" | "adopt", result: Result | null, extra: Partial<ReadOnlyJob<Result>> = {}): ReadOnlyJob<Result> {
  return {
    id: `${kind}-job`, kind, root_id: root.id, state: "completed", result, error: null,
    progress: { phase: kind === "scan" ? "classifying" : "adopting", done: 1, total: 1 },
    started_at: "", finished_at: "", ...extra,
  };
}

function renderPanel(library: Manga[] = []) {
  return render(
    <AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <ReadOnlyLibraries library={library} />
    </AppContext.Provider>,
  );
}

beforeEach(() => {
  vi.spyOn(api, "readOnlyLibraries").mockResolvedValue({ roots: [root] });
  vi.spyOn(api, "readOnlyLibraryAdoptJob").mockResolvedValue(job("adopt", adoptResult));
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers(); });

it("adopts only explicitly mapped groups and never guesses between editions", async () => {
  const twins = group("Twins", "ambiguous", {
    candidates: [{ id: "edition-a", title: "Twins", language: "en" }, { id: "edition-b", title: "Twins", language: "en" }],
  });
  vi.spyOn(api, "readOnlyLibraryScanJob").mockResolvedValue(job("scan", preview([group("Saga", "new"), twins])));
  const library = [{ id: "edition-a", title: "Twins", preferred_language: "en" }, { id: "edition-b", title: "Twins", preferred_language: "en" }] as Manga[];
  renderPanel(library);
  fireEvent.click(await screen.findByRole("button", { name: "Scan" }));
  const targets = (await screen.findAllByRole("combobox", { name: "Target series" })) as HTMLSelectElement[];
  expect(targets.map((target) => target.value)).toEqual(["__new_local_series__", ""]);
  expect(screen.getByText("Several series match: choose one")).toBeTruthy();
  expect(screen.getByText("1 file not adopted")).toBeTruthy();

  // The ambiguous group starts unselected; selecting it without a series blocks adoption.
  const [monitorBox, sagaBox, twinsBox] = screen.getAllByRole("checkbox") as HTMLInputElement[];
  expect(monitorBox).toBe(screen.getByRole("checkbox", { name: "Monitor the adopted series" }));
  expect([monitorBox.checked, sagaBox.checked, twinsBox.checked]).toEqual([false, true, false]);
  fireEvent.click(twinsBox);
  const adopt = screen.getByRole("button", { name: "Adopt 2 selected" }) as HTMLButtonElement;
  expect(adopt.disabled).toBe(true);
  fireEvent.change(targets[1], { target: { value: "edition-b" } });
  expect(adopt.disabled).toBe(false);
  fireEvent.click(adopt);
  await waitFor(() => expect(api.readOnlyLibraryAdoptJob).toHaveBeenCalled());
  expect(vi.mocked(api.readOnlyLibraryAdoptJob).mock.calls[0]).toEqual([
    "root-1",
    [
      { key: "Saga", new_series: { title: "Saga", language: "en", authors: [] } },
      { key: "Twins", target_manga_id: "edition-b" },
    ],
    false,
  ]);
});

it("maps a group to a catalogue work and opts in to monitoring", async () => {
  vi.spyOn(api, "readOnlyLibraryScanJob").mockResolvedValue(job("scan", preview([group("Shelf Copy", "new")])));
  vi.spyOn(api, "search").mockResolvedValue({
    results: [], errors: [], releases: [], release_matches: {},
    works: [{ id: "mb:377", provider: "catalogue", title: "Shelf Copy", year: 2001 } as WorkGroup],
  } as SearchResponse);
  renderPanel();
  fireEvent.click(await screen.findByRole("button", { name: "Scan" }));
  const [target] = (await screen.findAllByRole("combobox", { name: "Target series" })) as HTMLSelectElement[];
  fireEvent.change(target, { target: { value: "__catalogue_work__" } });
  const adopt = screen.getByRole("button", { name: "Adopt 1 selected" }) as HTMLButtonElement;
  // A catalogue target needs a chosen work.
  expect(adopt.disabled).toBe(true);
  expect((screen.getByRole("textbox", { name: "Search the catalogue" }) as HTMLInputElement).value).toBe("Shelf Copy");
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
  await screen.findByRole("combobox", { name: "Catalogue work" });
  expect(api.search).toHaveBeenCalledWith("Shelf Copy");
  fireEvent.click(screen.getByRole("checkbox", { name: "Monitor the adopted series" }));
  expect(adopt.disabled).toBe(false);
  fireEvent.click(adopt);
  await waitFor(() => expect(api.readOnlyLibraryAdoptJob).toHaveBeenCalled());
  expect(vi.mocked(api.readOnlyLibraryAdoptJob).mock.calls[0]).toEqual([
    "root-1",
    [{ key: "Shelf Copy", catalogue: { id: "mb:377", language: "en" } }],
    true,
  ]);
});

it("pre-selects confident catalogue matches and lists candidates for the rest", async () => {
  vi.spyOn(api, "readOnlyLibraryScanJob").mockResolvedValue(
    job("scan", preview([group("Shelf Copy", "new"), group("Loose Ends", "new"), group("Missing", "new")])),
  );
  const work = (id: string, title: string): CatalogueMatchCandidate => ({
    id, external_id: id.slice(3), title, native_title: null, alternate_titles: [], year: 2001, cover_url: null, authors: [],
    in_library: false, library_manga_id: null, exact: title === "Shelf Copy",
  });
  const match = vi.spyOn(api, "readOnlyLibraryCatalogueMatches").mockResolvedValue({
    matches: [
      { key: "Shelf Copy", title: "Shelf Copy", status: "matched", confident: "mb:377", candidates: [work("mb:377", "Shelf Copy")], error: null },
      { key: "Loose Ends", title: "Loose Ends", status: "choose", confident: null, candidates: [work("mb:5", "Loose Ends Again"), work("mb:6", "Loose")], error: null },
      { key: "Missing", title: "Missing", status: "not_found", confident: null, candidates: [], error: null },
    ],
    summary: { matched: 1, choose: 1, not_found: 1, error: 0 },
  });
  renderPanel();
  fireEvent.click(await screen.findByRole("button", { name: "Scan" }));
  fireEvent.click(await screen.findByRole("button", { name: "Match new series in the catalogue" }));
  expect(await screen.findByText("Catalogue: 1 matched, 1 need a choice, 1 not found.")).toBeTruthy();
  expect(match).toHaveBeenCalledWith("root-1", [
    { key: "Shelf Copy", title: "Shelf Copy" },
    { key: "Loose Ends", title: "Loose Ends" },
    { key: "Missing", title: "Missing" },
  ]);
  const targets = screen.getAllByRole("combobox", { name: "Target series" }) as HTMLSelectElement[];
  expect(targets.map((target) => target.value)).toEqual(["__catalogue_work__", "__catalogue_work__", "__new_local_series__"]);
  const [confident, loose] = screen.getAllByRole("combobox", { name: "Catalogue work" }) as HTMLSelectElement[];
  expect(confident.value).toBe("mb:377");
  expect(loose.value).toBe("");
  // Nothing is adopted until the operator chooses and presses Adopt.
  const adopt = screen.getByRole("button", { name: "Adopt 3 selected" }) as HTMLButtonElement;
  expect(adopt.disabled).toBe(true);
  expect(api.readOnlyLibraryAdoptJob).not.toHaveBeenCalled();
  fireEvent.change(loose, { target: { value: "mb:6" } });
  expect(adopt.disabled).toBe(false);
  fireEvent.click(adopt);
  await waitFor(() => expect(api.readOnlyLibraryAdoptJob).toHaveBeenCalled());
  expect(vi.mocked(api.readOnlyLibraryAdoptJob).mock.calls[0][1]).toEqual([
    { key: "Shelf Copy", catalogue: { id: "mb:377", language: "en" } },
    { key: "Loose Ends", catalogue: { id: "mb:6", language: "en" } },
    { key: "Missing", new_series: { title: "Missing", language: "en", authors: [] } },
  ]);
});

it("follows a long scan with progress and can cancel it", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const running = job<ReadOnlyScan>("scan", null, { state: "running", progress: { phase: "scanning", done: 42, total: null } });
  vi.spyOn(api, "readOnlyLibraryScanJob").mockResolvedValue(running);
  const poll = vi.spyOn(api, "readOnlyLibraryJob").mockResolvedValue({ ...running, state: "cancelled" });
  vi.spyOn(api, "readOnlyLibraryJobCancel").mockResolvedValue(running);
  renderPanel();
  fireEvent.click(await screen.findByRole("button", { name: "Scan" }));
  expect(await screen.findByText("Reading the folder: 42 entries so far")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(api.readOnlyLibraryJobCancel).toHaveBeenCalledWith("scan-job");
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1100);
  });
  await waitFor(() => expect(poll).toHaveBeenCalledWith("scan-job"));
  await waitFor(() => expect(screen.queryByText("Reading the folder: 42 entries so far")).toBeNull());
  expect(screen.queryByRole("combobox", { name: "Target series" })).toBeNull();
});

it("links readable adopted books to the built-in reader", async () => {
  const volume = (extra: Partial<AdoptedVolume>): AdoptedVolume => ({
    chapter_id: "adopted-1", manga_id: "saga", series_title: "Saga", unit: "volume", volume: "1", chapter: null,
    readable: true, relative_path: "Saga/Saga v01.cbz", path: "/path/to/comics/Saga/Saga v01.cbz", format: "zip",
    root_id: root.id, root_label: root.label, state: "available", available: true, ...extra,
  });
  vi.spyOn(api, "readOnlyLibraries").mockResolvedValue({ roots: [{ ...root, volumes: 3 }] });
  vi.spyOn(api, "readOnlyLibraryVolumes").mockResolvedValue({
    volumes: [
      volume({}),
      volume({ chapter_id: "adopted-2", unit: "chapter", volume: null, chapter: "7", relative_path: "Saga/Saga c007.cbz" }),
      volume({ chapter_id: "adopted-3", volume: "2", format: "pdf", readable: false, relative_path: "Saga/Saga v02.pdf" }),
    ],
  });
  renderPanel();
  fireEvent.click(await screen.findByRole("button", { name: "Volumes" }));
  const links = (await screen.findAllByRole("link", { name: /Read/ })) as HTMLAnchorElement[];
  expect(links.map((link) => link.getAttribute("href"))).toEqual(["#/reader/adopted-1", "#/reader/adopted-2"]);
  expect(screen.getByText("Chapter 7")).toBeTruthy();
  expect(screen.getByText("Not readable in the built-in reader")).toBeTruthy();
});
