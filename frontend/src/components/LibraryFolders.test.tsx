import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { LibraryRoot } from "../types";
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

it("names the folder of a series outside the main library", async () => {
  const roots = vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [main, comics] });
  show(<SeriesFolder rootId={null} />);
  expect(roots).not.toHaveBeenCalled();
  show(<SeriesFolder rootId="abc" />);
  expect(await screen.findByText("Folder: Comics")).toBeTruthy();
});
