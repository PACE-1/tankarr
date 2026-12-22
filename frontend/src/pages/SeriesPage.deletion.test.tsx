import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { DeleteResult, Manga, MangaDeletionPreview } from "../types";
import { DeleteModal } from "./SeriesPage";

const preview = { existing_files: 12, size_bytes: 5 * 1024 * 1024 } as MangaDeletionPreview;
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

function mount() {
  const deleted = vi.fn();
  render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) }}>
    <DeleteModal manga={{ id: "example", title: "Example" } as Manga} onClose={vi.fn()} onDeleted={deleted} />
  </AppContext.Provider>);
  return deleted;
}
const checkbox = () => screen.getByRole("checkbox") as HTMLInputElement;

it.each([true, false])("keeps the files unless asked, and shows their count and size (delete files: %s)", async (deleteFiles) => {
  vi.spyOn(api, "deleteMangaPreview").mockResolvedValue(preview);
  const result = { deleted: true, cleanup_pending: deleteFiles } as DeleteResult;
  const remove = vi.spyOn(api, "deleteManga").mockResolvedValue(result);
  const deleted = mount();
  expect(checkbox().checked).toBe(false);
  await screen.findByText("12 files on disk (5.0 MB)");
  if (deleteFiles) fireEvent.click(checkbox());
  fireEvent.click(screen.getByRole("button", { name: "Delete" }));
  await waitFor(() => expect(deleted).toHaveBeenCalledWith(result, deleteFiles));
  expect(remove).toHaveBeenCalledWith("example", deleteFiles);
});

it("cannot delete files that were not counted, but can still remove the series", async () => {
  const count = vi.spyOn(api, "deleteMangaPreview").mockRejectedValueOnce(new Error("Library offline")).mockResolvedValue(preview);
  mount();
  await screen.findByText(/Library offline/);
  expect(checkbox().disabled).toBe(true);
  expect((screen.getByRole("button", { name: "Delete" }) as HTMLButtonElement).disabled).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Count files again" }));
  await screen.findByText("12 files on disk (5.0 MB)");
  expect(count).toHaveBeenCalledTimes(2);
  expect(checkbox().disabled).toBe(false);
});
