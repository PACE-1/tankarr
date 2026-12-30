import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { Manga } from "../types";
import SeriesPage from "./SeriesPage";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const manga = (title: string) => ({
  id: "one", title, metadata_title: title, source_title: title, authors: [], description: "", preferred_language: "en",
  provider: "catalogue", chapter_count: 0, downloaded_count: 0, chapters: [], monitored: true, monitor_mode: "all", available_languages: ["en"],
}) as unknown as Manga;

it("reopens Edit with the reloaded series after a catalogue ID is pinned", async () => {
  const source = { source: "mangabaka", label: "MangaBaka", editable: true, configured: true, manual_url: null, origin: "automatic" };
  const detail = vi.spyOn(api, "manga").mockResolvedValue(manga("Old title"));
  vi.spyOn(api, "seriesUnits").mockResolvedValue({ manga_id: "one", mode: "flat", series_unit: "chapters", form: "chapters", edition_book_count: null, expected_book_count: null, warning: null, hints: [], books: [], unassigned_chapters: [] });
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "torrents").mockResolvedValue([]);
  vi.spyOn(api, "readerLink").mockRejectedValue(new Error("Unavailable"));
  vi.spyOn(api, "qualityProfiles").mockResolvedValue([]);
  vi.spyOn(api, "metadataCorrelations").mockResolvedValue({ sources: [source] } as never);
  const pin = vi.spyOn(api, "updateMetadataCorrelations").mockResolvedValue({ correlations: { sources: [source] } } as never);
  render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><SeriesPage id="one" /></AppContext.Provider>);
  await screen.findByRole("heading", { name: "Old title" });
  fireEvent.click(screen.getByRole("button", { name: /^Edit/ }));
  fireEvent.click(screen.getByRole("button", { name: "Metadata sources…" }));
  let reload!: (value: Manga) => void;
  detail.mockReturnValue(new Promise((resolve) => { reload = resolve; }));
  fireEvent.change(await screen.findByLabelText("MangaBaka exact series URL or ID"), { target: { value: "42" } });
  fireEvent.click(screen.getByRole("button", { name: "Save & enrich" }));
  await waitFor(() => expect(pin).toHaveBeenCalled());
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  expect(screen.queryByRole("heading", { name: /^Edit / })).toBeNull();
  await act(async () => { reload(manga("New title")); });
  expect(await screen.findByRole("heading", { name: "Edit New title" })).toBeTruthy();
  // The title choice is the dialog's; the source picker behind it keeps its own search text.
  expect(screen.getByLabelText<HTMLSelectElement>("Choose a known title").value).toBe("New title");
});
