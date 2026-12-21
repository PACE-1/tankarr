import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import LibraryOrphanFiles from "./LibraryOrphanFiles";

const folders = [
  { folder: "First series", files: 2, bytes: 2048, sample: ["a.cbz", "b.cbz"], snapshot: "one" },
  { folder: "Second series", files: 1, bytes: 1024, sample: ["c.cbz"], snapshot: "two" },
];
const notify = vi.fn();

beforeEach(() => {
  notify.mockReset();
  vi.spyOn(api, "libraryOrphans").mockResolvedValue({ available: true, count: 3, bytes: 3072, folders });
  vi.spyOn(api, "recycleLibraryOrphans").mockResolvedValue({ recycled: 3, folders: [], errors: [] });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

async function recycleAll(confirmed: boolean) {
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(confirmed);
  render(
    <AppContext.Provider value={{ health: null, notify, refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <LibraryOrphanFiles onRecycled={async () => {}} />
    </AppContext.Provider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: /Move all listed files/ }));
  return String(confirm.mock.calls[0]?.[0]);
}

it("removes nothing until the listed folders, count and size are confirmed", async () => {
  const question = await recycleAll(false);
  expect(question).toContain("Move 3 untracked files (3");
  expect(question).toContain("First series (2)");
  expect(question).toContain("Second series (1)");
  expect(api.recycleLibraryOrphans).not.toHaveBeenCalled();
});

it("recycles exactly the folders that were listed", async () => {
  await recycleAll(true);
  await waitFor(() => expect(api.recycleLibraryOrphans).toHaveBeenCalledWith(folders));
});

it("lists the files again when the server refuses an outdated list", async () => {
  vi.mocked(api.recycleLibraryOrphans).mockRejectedValue(new Error("The untracked files changed"));
  await recycleAll(true);
  await waitFor(() => expect(api.libraryOrphans).toHaveBeenCalledTimes(2));
  expect(notify).toHaveBeenCalledWith("error", expect.stringContaining("changed"));
});
