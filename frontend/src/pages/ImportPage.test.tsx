import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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

it("keeps the upload until every failed group has been imported", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const titled = (key: string) => ({ ...group(key, "1", null), title: key });
    vi.spyOn(api, "importCreateUpload").mockResolvedValue({ upload_id: "upload" });
    vi.spyOn(api, "importUploadFile").mockResolvedValue({ path: "a.cbz", size: 4 });
    vi.spyOn(api, "importScanUpload").mockResolvedValue({
      root: "Selected files", groups: ["good", "bad", "worse"].map(titled), rar_supported: false, upload_id: "upload", skipped: [],
    });
    const discard = vi.spyOn(api, "importDeleteUpload").mockResolvedValue(undefined as never);
    vi.mocked(api.importStart).mockResolvedValue({ running: true });
    const finish = async (errors: { group: string; path?: string; error: string }[]) => {
      vi.mocked(api.importStatus).mockResolvedValue({ running: false, finished: true, errors });
      await screen.findByText("Importing…");
      await act(() => vi.advanceTimersByTimeAsync(2000));
      await screen.findByText("Import finished");
    };
    const { container } = render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><ImportPage /></AppContext.Provider>);
    fireEvent.change(container.querySelector<HTMLInputElement>('input[type="file"][accept]')!, { target: { files: [new File(["x"], "a.cbz")] } });
    for (const target of await screen.findAllByRole("combobox", { name: "Target series" })) {
      fireEvent.change(target, { target: { value: "__new_local_series__" } });
    }
    fireEvent.click(screen.getByRole("button", { name: "Import 3 selected" }));
    await waitFor(() => expect(api.importStart).toHaveBeenCalledTimes(1));
    await finish([{ group: "bad", path: "bad.cbz", error: "Broken" }, { group: "worse", error: "Refused" }]);
    expect(discard).not.toHaveBeenCalled();

    // Only the failures stay selected. Retry one of them: the other still needs the files.
    expect(screen.getByRole("button", { name: "Import 2 selected" })).toBeTruthy();
    const worse = () => screen.getAllByRole("checkbox")[2];
    fireEvent.click(worse());
    fireEvent.click(screen.getByRole("button", { name: "Import 1 selected" }));
    await waitFor(() => expect(api.importStart).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.importStart).mock.calls[1][0].map((entry) => entry.key)).toEqual(["bad"]);
    await finish([]);
    expect(discard).not.toHaveBeenCalled();

    fireEvent.click(worse());
    fireEvent.click(screen.getByRole("button", { name: "Import 1 selected" }));
    await waitFor(() => expect(api.importStart).toHaveBeenCalledTimes(3));
    await finish([]);
    expect(discard).toHaveBeenCalledExactlyOnceWith("upload");
  } finally {
    vi.useRealTimers();
  }
});

it("offers the file and folder pickers once, before and after a scan", async () => {
  vi.spyOn(api, "importScan").mockResolvedValue({ root: "drop", groups: [group("one", "1", null)], skipped: [], rar_supported: false });
  render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><ImportPage /></AppContext.Provider>);
  expect(await screen.findAllByRole("button", { name: "Choose files" })).toHaveLength(1);
  expect(screen.getAllByRole("button", { name: "Choose folder" })).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Scan drop folder" }));
  await screen.findByRole("combobox", { name: "Target series" });
  expect(screen.getAllByRole("button", { name: "Choose files" })).toHaveLength(1);
});

it.each([
  [false, "Issues", "Issue"],
  [true, "Books", "Book"],
])("speaks of a comic target in its own unit (collected: %s)", async (collected, many, one) => {
  vi.mocked(api.library).mockResolvedValue([{
    id: "comic", title: "Comic", authors: [], preferred_language: "en", effective_series_unit: "chapters", category: "comic", metadata: { collected },
  } as unknown as Manga]);
  const bare = group("bare", "1", null);
  bare.items[0].unlabelled_number = true;
  const [target] = await scan([bare]);
  fireEvent.change(target, { target: { value: "comic" } });
  expect(screen.getByRole("button", { name: many })).toBeTruthy();
  expect(screen.getByRole("textbox", { name: one })).toBeTruthy();
  expect(screen.queryByText(/^Chapters?$/)).toBeNull();
});
