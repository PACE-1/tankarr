import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { ImportGroup, Manga } from "../types";
import ImportPage from "./ImportPage";

function group(key: string, volume: string | null, chapter: string | null): ImportGroup {
  return {
    key, title: "Series", authors: [], total_size: 100,
    items: [{ path: `${key}.cbz`, kind: "archive", size: 100, images: 3, series_hint: "Series", volume, chapter, chapter_title: "" }],
  };
}

beforeEach(() => {
  vi.spyOn(api, "library").mockResolvedValue([]);
  vi.spyOn(api, "importStatus").mockResolvedValue({ running: false });
  vi.spyOn(api, "importStart").mockResolvedValue({ running: false, finished: true });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

async function scan(groups: ImportGroup[]) {
  vi.spyOn(api, "importScan").mockResolvedValue({ root: "drop", groups, skipped: [], rar_supported: false });
  render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><ImportPage /></AppContext.Provider>);
  fireEvent.click(screen.getByRole("button", { name: "Scan drop folder" }));
  return screen.findAllByRole("combobox", { name: "Target series" });
}

it("requires a number for an ambiguous file instead of using its list position", async () => {
  const [target] = await scan([group("ambiguous", null, null)]);
  fireEvent.change(target, { target: { value: "__new_local_series__" } });
  const number = screen.getByRole("textbox", { name: "Volume" }) as HTMLInputElement;
  const submit = screen.getByRole("button", { name: "Import 1 selected" }) as HTMLButtonElement;
  expect(number.value).toBe("");
  expect(submit.disabled).toBe(true);
  fireEvent.change(number, { target: { value: "2" } });
  fireEvent.click(submit);
  await waitFor(() => expect(api.importStart).toHaveBeenCalled());
  expect(vi.mocked(api.importStart).mock.calls[0][0][0].items[0].volume).toBe("2");
});

it("preserves both units when the groups target the same series followed as volumes", async () => {
  vi.mocked(api.library).mockResolvedValue([{ id: "series", title: "Series", authors: [], preferred_language: "en", series_unit_override: "volumes" } as unknown as Manga]);
  const targets = await scan([group("volumes", "1", null), group("chapters", null, "148")]);
  for (const target of targets) fireEvent.change(target, { target: { value: "series" } });
  fireEvent.click(screen.getByRole("button", { name: "Import 2 selected" }));
  await waitFor(() => expect(api.importStart).toHaveBeenCalled());
  const groups = vi.mocked(api.importStart).mock.calls[0][0];
  expect(groups.map((entry) => [entry.unit, entry.items[0].volume, entry.items[0].chapter])).toEqual([
    ["volumes", "1", null], ["chapters", null, "148"],
  ]);
});

it("uploads an EPUB chosen in the file picker and lists what was left out", async () => {
  vi.spyOn(api, "importCreateUpload").mockResolvedValue({ upload_id: "upload" });
  const upload = vi.spyOn(api, "importUploadFile").mockResolvedValue({ path: "Series v01.epub", size: 4 });
  vi.spyOn(api, "importScanUpload").mockResolvedValue({
    root: "Selected files", groups: [], rar_supported: false, upload_id: "upload",
    skipped: [{ path: "Series v01.epub", reason: "EPUB is DRM-protected" }],
  });
  const { container } = render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><ImportPage /></AppContext.Provider>);
  const epub = new File(["book"], "Series v01.epub");
  const input = container.querySelector<HTMLInputElement>('input[type="file"][accept]')!;
  fireEvent.change(input, { target: { files: [epub, new File(["x"], "notes.docx")] } });
  await waitFor(() => expect(upload).toHaveBeenCalledWith("upload", "Series v01.epub", epub));
  expect(await screen.findByText("Series v01.epub · EPUB is DRM-protected")).toBeTruthy();
  expect(screen.getByText("notes.docx · Unsupported file type")).toBeTruthy();
});

it("files a bare number as the issue of a series followed in issues", async () => {
  vi.mocked(api.library).mockResolvedValue([{ id: "comic", title: "Comic", authors: [], preferred_language: "en", effective_series_unit: "chapters" } as unknown as Manga]);
  const bare = group("bare", "1", null);
  bare.items[0].unlabelled_number = true;
  const [target] = await scan([bare]);
  fireEvent.change(target, { target: { value: "comic" } });
  fireEvent.click(screen.getByRole("button", { name: "Import 1 selected" }));
  await waitFor(() => expect(api.importStart).toHaveBeenCalled());
  const [entry] = vi.mocked(api.importStart).mock.calls[0][0];
  expect([entry.unit, entry.items[0].volume, entry.items[0].chapter]).toEqual(["chapters", null, "1"]);
});

it("keeps an explicit volume a volume in a series followed in chapters", async () => {
  vi.mocked(api.library).mockResolvedValue([{ id: "comic", title: "Comic", authors: [], preferred_language: "en", effective_series_unit: "chapters" } as unknown as Manga]);
  const [target] = await scan([group("explicit", "2", null)]);
  fireEvent.change(target, { target: { value: "comic" } });
  fireEvent.click(screen.getByRole("button", { name: "Import 1 selected" }));
  await waitFor(() => expect(api.importStart).toHaveBeenCalled());
  const [entry] = vi.mocked(api.importStart).mock.calls[0][0];
  expect([entry.unit, entry.items[0].volume]).toEqual(["volumes", "2"]);
});
