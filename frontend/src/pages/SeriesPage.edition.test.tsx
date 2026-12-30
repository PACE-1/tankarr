import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { Manga } from "../types";
import { EditModal } from "./SeriesPage";

afterEach(cleanup);
it("submits a main-chapter total below the count including decimals for server validation", async () => {
  const item = {
    id: "edition", title: "Example", authors: [], preferred_language: "en", monitor_mode: "all",
    available_languages: ["en"], downloaded_count: 47, chapter_count: 45,
    expected_count_override: 45, expected_count_unit_override: "chapter",
    library_count: { unit: "chapter", downloaded_count: 45, total_count: 45 },
  } as unknown as Manga;
  vi.spyOn(api, "updateManga").mockResolvedValue(item);
  const saved = vi.fn().mockResolvedValue(undefined);
  render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) }}><EditModal manga={item} onClose={vi.fn()} onSaved={saved} onOpenCover={vi.fn()} onOpenMetadata={vi.fn()} /></AppContext.Provider>);
  const input = screen.getByLabelText("Managed edition total") as HTMLInputElement;
  expect(screen.queryByLabelText("Translation fallback")).toBeNull();
  expect(screen.queryByLabelText("Source languages, in order")).toBeNull();
  fireEvent.change(input, { target: { value: "44" } });
  expect(input.validity.valid).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(api.updateManga).toHaveBeenCalledWith("edition", { expected_count_override: 44 });
});

it("does not reuse a chapter override as a volume total or clear it on an unrelated save", async () => {
  const item = {
    id: "books", title: "Example", authors: [], preferred_language: "en", monitor_mode: "all",
    available_languages: ["en"], downloaded_count: 3, chapter_count: 30,
    expected_count_override: 27, expected_count_unit_override: "chapter",
    library_count: { unit: "volume", downloaded_count: 3, total_count: 3 },
  } as unknown as Manga;
  const update = vi.spyOn(api, "updateManga").mockResolvedValue(item);
  update.mockClear();
  const saved = vi.fn().mockResolvedValue(undefined);
  render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) }}><EditModal manga={item} onClose={vi.fn()} onSaved={saved} onOpenCover={vi.fn()} onOpenMetadata={vi.fn()} /></AppContext.Provider>);
  const mode = document.querySelector("#series-expected-count-mode") as HTMLSelectElement;
  expect(mode.value).toBe("automatic");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(update).not.toHaveBeenCalled();
  cleanup();
  render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) }}><EditModal manga={item} onClose={vi.fn()} onSaved={saved} onOpenCover={vi.fn()} onOpenMetadata={vi.fn()} /></AppContext.Provider>);
  fireEvent.change(document.querySelector("#series-expected-count-mode")!, { target: { value: "manual" } });
  expect((screen.getByLabelText("Managed edition total") as HTMLInputElement).value).toBe("3");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(update).toHaveBeenCalledWith("books", { expected_count_override: 3 }));
});

it("checks the book total before it renames the series", async () => {
  const item = {
    id: "rename", title: "Example", authors: [], preferred_language: "en", monitor_mode: "all",
    available_languages: ["en"], downloaded_count: 1, chapter_count: 2, edition_book_count: 3,
    library_count: { unit: "chapter", downloaded_count: 1, total_count: 2 },
  } as unknown as Manga;
  const rename = vi.spyOn(api, "renameManga").mockRejectedValue(new Error("Not expected"));
  const notify = vi.fn();
  render(<AppContext.Provider value={{ health: null, notify, refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><EditModal manga={item} onClose={vi.fn()} onSaved={vi.fn()} onOpenCover={vi.fn()} onOpenMetadata={vi.fn()} /></AppContext.Provider>);
  fireEvent.change(screen.getByDisplayValue("Example"), { target: { value: "Renamed" } });
  fireEvent.change(screen.getByDisplayValue("3"), { target: { value: "0" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(notify).toHaveBeenCalledWith("error", "Books in this edition must be a whole number between 1 and 100000."));
  expect(rename).not.toHaveBeenCalled();
});

it("never writes back values that changed on the server while the dialog was open", async () => {
  const item = {
    id: "stale", title: "Old title", metadata_title: "Old title", title_overridden: true, authors: [],
    preferred_language: "en", monitor_mode: "all", available_languages: ["en"], downloaded_count: 1, chapter_count: 2,
    library_count: { unit: "chapter", downloaded_count: 1, total_count: 2 },
  } as unknown as Manga;
  const fresh = { ...item, title: "New title", metadata_title: "New title", title_overridden: false, monitor_mode: "none" } as unknown as Manga;
  const rename = vi.spyOn(api, "renameManga").mockResolvedValue({} as never);
  const update = vi.spyOn(api, "updateManga").mockResolvedValue(fresh);
  rename.mockClear();
  update.mockClear();
  const saved = vi.fn().mockResolvedValue(undefined);
  const dialog = (manga: Manga) => <AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><EditModal manga={manga} onClose={vi.fn()} onSaved={saved} onOpenCover={vi.fn()} onOpenMetadata={vi.fn()} /></AppContext.Provider>;
  const view = render(dialog(item));
  view.rerender(dialog(fresh));
  fireEvent.change(screen.getByLabelText("Reading mode"), { target: { value: "webtoon" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(rename).not.toHaveBeenCalled();
  expect(update).toHaveBeenCalledExactlyOnceWith("stale", { reader_mode: "webtoon" });
});
