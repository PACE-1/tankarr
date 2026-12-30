import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { LibraryMove, LibraryRoot } from "../types";
import LibraryFolders from "./LibraryFolders";
import { LibraryFolderChoice, SeriesFolder } from "./SeriesFolder";

const main: LibraryRoot = {
  id: "default", path: "/path/to/library", label: "", main: true, categories: [], reader_library: "",
  series: 3, available: true, reason: null, free_bytes: 2048, total_bytes: 4096,
};
const comics: LibraryRoot = { ...main, id: "abc", path: "/path/to/comics", label: "Comics", main: false, categories: ["comic"], series: 1 };

function show(node: React.ReactNode) {
  const notify = vi.fn();
  render(<AppContext.Provider value={{ health: null, notify, refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>{node}</AppContext.Provider>);
  return notify;
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("adds a folder with the kinds of series that go there", async () => {
  vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [main, { ...comics, series: 0 }] });
  const add = vi.spyOn(api, "addLibraryRoot").mockResolvedValue(comics);
  show(<LibraryFolders />);
  fireEvent.click(await screen.findByRole("button", { name: "Add library folder" }));
  fireEvent.change(screen.getByLabelText("Folder"), { target: { value: " /path/to/novels " } });
  // Comics already go to another folder.
  expect((screen.getByRole("checkbox", { name: /^Comic/ }) as HTMLInputElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole("checkbox", { name: "Novel" }));
  fireEvent.click(screen.getByRole("button", { name: "Save folder" }));
  await waitFor(() => expect(add).toHaveBeenCalledWith({ path: "/path/to/novels", label: "", categories: ["novel"], reader_library: "" }));
});

it("shares a folder with a read-only library only when asked, and edits it later", async () => {
  vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [main, comics] });
  const add = vi.spyOn(api, "addLibraryRoot").mockResolvedValue(comics);
  const update = vi.spyOn(api, "updateLibraryRoot").mockResolvedValue(comics);
  show(<LibraryFolders />);
  fireEvent.click(await screen.findByRole("button", { name: "Add library folder" }));
  fireEvent.change(screen.getByLabelText("Folder"), { target: { value: "/path/to/manga" } });
  fireEvent.click(screen.getByRole("checkbox", { name: "Save new series next to a read-only library" }));
  fireEvent.click(screen.getByRole("button", { name: "Save folder" }));
  await waitFor(() => expect(add).toHaveBeenCalledWith(expect.objectContaining({ path: "/path/to/manga", share_readonly: true })));
  fireEvent.click(await screen.findByRole("button", { name: "Edit Comics" }));
  expect(screen.queryByRole("checkbox", { name: /read-only library/ })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Save folder" }));
  await waitFor(() => expect(update).toHaveBeenCalledWith("abc", { label: "Comics", categories: ["comic"], reader_library: "" }));
});

it("shows a folder that is away and does not offer to remove one with series", async () => {
  vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [main, { ...comics, available: false, reason: "No marker", free_bytes: null }] });
  show(<LibraryFolders />);
  expect(await screen.findByText("Not available")).toBeTruthy();
  expect(screen.getByText("Its series are left untouched until the folder is back.")).toBeTruthy();
  expect((screen.getByRole("button", { name: "Remove Comics" }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.queryByRole("button", { name: /Remove Main/ })).toBeNull();
});

it("offers the folder in the Add dialog only when there is a choice", async () => {
  const roots = vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [main] });
  const change = vi.fn();
  show(<LibraryFolderChoice value="" onChange={change} />);
  await waitFor(() => expect(roots).toHaveBeenCalled());
  expect(screen.queryByRole("combobox")).toBeNull();
  cleanup();

  roots.mockResolvedValue({ roots: [main, comics] });
  show(<LibraryFolderChoice value="" onChange={change} />);
  fireEvent.change(await screen.findByRole("combobox", { name: "Library folder" }), { target: { value: "abc" } });
  expect(change).toHaveBeenCalledWith("abc");
});

const series = { mangaId: "m1", title: "Example", rootId: null };

it("says nothing about folders on the series page when there is only one", async () => {
  const roots = vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [main] });
  const moves = vi.spyOn(api, "libraryMoves").mockResolvedValue({ moves: [] });
  show(<SeriesFolder {...series} onMoved={vi.fn()} />);
  await waitFor(() => expect(roots).toHaveBeenCalled());
  expect(screen.queryByText(/Folder/)).toBeNull();
  expect(moves).not.toHaveBeenCalled();
});

it("moves a series and reloads the page when it is done", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [main, comics] });
  const moves = vi.spyOn(api, "libraryMoves").mockResolvedValue({ moves: [] });
  const copying: LibraryMove = {
    id: "move", manga_id: "m1", source: "default", target: "abc", state: "copying", message: "", bytes_done: 1024, bytes_total: 2048,
  };
  const start = vi.spyOn(api, "moveSeries").mockResolvedValue(copying);
  const moved = vi.fn();
  show(<SeriesFolder {...series} onMoved={moved} />);
  expect(await screen.findByText("Folder: Main library")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Move to another folder" }));
  fireEvent.click(await screen.findByRole("button", { name: "Move series" }));
  await waitFor(() => expect(start).toHaveBeenCalledWith("m1", "abc"));
  expect((await screen.findByRole("status")).textContent).toContain("Copying the files");
  expect(screen.queryByRole("button", { name: "Move to another folder" })).toBeNull();
  expect(moved).not.toHaveBeenCalled();
  moves.mockResolvedValue({ moves: [] });
  await vi.advanceTimersByTimeAsync(3100);
  await waitFor(() => expect(moved).toHaveBeenCalled());
  vi.useRealTimers();
});

it("explains a move that stopped and lets the operator dismiss it", async () => {
  vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [main, comics] });
  vi.spyOn(api, "libraryMoves").mockResolvedValue({ moves: [{
    id: "move", manga_id: "m1", source: "default", target: "abc", state: "failed", message: "The disk of the new folder is full", bytes_done: 0, bytes_total: 0,
  }] });
  const cancel = vi.spyOn(api, "cancelLibraryMove").mockResolvedValue({ cancelled: "move" });
  show(<SeriesFolder {...series} onMoved={vi.fn()} />);
  expect((await screen.findByRole("status")).textContent).toContain("disk of the new folder is full");
  fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  await waitFor(() => expect(cancel).toHaveBeenCalledWith("move"));
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
});
