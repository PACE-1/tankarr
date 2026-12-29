import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { HistoryPayload, Job, TorrentDownload } from "../types";
import HistoryPage from "./HistoryPage";

const job: Job = {
  id: 7, manga_id: "alpha", manga_title: "Alpha", manga_cover_url: null, manga_source_name: null, manga_source_id: null,
  chapter_id: "chapter-two", chapter_volume: null, chapter_number: "2", chapter_title: "Chapter 2", chapter_groups: [], chapter_provider: "mangadex", chapter_source_name: null, chapter_source_url: null,
  requested_language: "en", status: "failed", progress: 0, message: "Chapter download failed.", result_path: null, language_evidence: {}, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-02T00:00:00Z",
};
const torrent: TorrentDownload = {
  id: 7, manga_id: "beta", manga_title: "Beta", manga_cover_url: null, manga_source_name: null,
  title: "Beta release", status: "imported", imported_paths: ["/srv/library/Beta/Example v12.cbz"], progress: 1, size_bytes: 512, source: "prowlarr", protocol: "torrent", message: "Imported one book.",
  source_id: "fixture-release", info_hash: "fixture-hash", language: "en", category: "manga", indexer: "Example indexer", seeders: 1, leechers: 0, trusted: false, remake: false, volume_hint: "12", chapter_hint: null, publish_at: null, source_url: "", qbit_state: null, content_path: null,
  language_evidence: { import_decisions: { imported_paths: ["/srv/library/Beta/Example v12.cbz"], already_owned_paths: ["Example v01.cbz"], skipped: [{ path: "extras.cbz", reason: "unnumbered" }] } }, client_url: null, review_reason: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-03T00:00:00Z",
};
const page = (jobs: Job[], torrents: TorrentDownload[], total = jobs.length + torrents.length): HistoryPayload => ({
  total, counts: { completed: total - 1, failed: 1 }, series: ["Alpha", "Beta"],
  records: [...torrents.map((item) => ({ kind: "torrent" as const, torrent: item })), ...jobs.map((item) => ({ kind: "job" as const, job: item }))],
});
const notify = vi.fn();
beforeEach(() => {
  notify.mockReset();
  vi.spyOn(api, "history").mockResolvedValue(page([job], [torrent]));
  vi.spyOn(api, "releaseBlocklist").mockResolvedValue([]);
  vi.spyOn(api, "retryJob").mockResolvedValue(job);
  vi.spyOn(api, "retryTorrent").mockResolvedValue(torrent);
  vi.spyOn(api, "deleteJob").mockResolvedValue(job);
  vi.spyOn(api, "discardTorrent").mockResolvedValue({ id: 7, discarded: true, torrent_files_deleted: false });
});
afterEach(cleanup);
function history() { return render(<AppContext.Provider value={{ health: null, notify, refreshJobs: vi.fn().mockResolvedValue(undefined), refreshHealth: vi.fn().mockResolvedValue(undefined) }}><HistoryPage /></AppContext.Provider>); }
function row(series: string) { return screen.getByRole("link", { name: series }).closest("tr")!; }
function seriesOrder() { return screen.getAllByRole("row").slice(1).map((item) => within(item).getByRole("link").textContent); }

it("shows jobs and releases with overlapping IDs in one server-ordered page", async () => {
  const errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
  history();
  await screen.findByRole("link", { name: "Beta" });
  expect(screen.getByRole("link", { name: "Alpha" })).toBeTruthy();
  expect(seriesOrder()).toEqual(["Beta", "Alpha"]);
  expect(screen.getByText("2 history records")).toBeTruthy();
  expect(vi.mocked(api.history).mock.calls[0][0]).toEqual({ state: undefined, q: "", sort: "updated", descending: true, limit: 20, offset: 0 });
  expect(errors.mock.calls.flat().join(" ")).not.toContain("same key");
});

it("retries jobs and torrents through their own APIs even when IDs overlap", async () => {
  vi.mocked(api.history).mockResolvedValue(page([job], [{ ...torrent, status: "failed" }]));
  history();
  await screen.findByRole("link", { name: "Beta" });
  const releaseRetry = within(row("Beta")).getByTitle("Retry download");
  fireEvent.click(releaseRetry);
  await waitFor(() => expect((releaseRetry as HTMLButtonElement).disabled).toBe(false));
  expect(api.retryTorrent).toHaveBeenCalledWith(7);
  expect(api.retryJob).not.toHaveBeenCalled();
  fireEvent.click(within(row("Alpha")).getByTitle("Retry download"));
  await waitFor(() => expect(api.retryJob).toHaveBeenCalledWith(7, { overrideQuality: false }));
  expect(api.retryTorrent).toHaveBeenCalledOnce();
});

it("keeps torrent history informational and removes only provider job records", async () => {
  history();
  await screen.findByRole("link", { name: "Beta" });
  expect(within(row("Beta")).queryByTitle("Remove from history")).toBeNull();
  fireEvent.click(within(row("Alpha")).getByTitle("Remove from history"));
  await waitFor(() => expect(api.deleteJob).toHaveBeenCalledWith(7));
  expect(api.discardTorrent).not.toHaveBeenCalled();
});

it("asks the server for filters, sorting and later pages, so old failures stay reachable", async () => {
  vi.mocked(api.history).mockResolvedValue(page([job], [torrent], 620));
  history();
  await screen.findByRole("link", { name: "Beta" });
  const last = () => vi.mocked(api.history).mock.lastCall![0];
  fireEvent.click(screen.getByRole("button", { name: "Last page" }));
  await waitFor(() => expect(last().offset).toBe(600));
  fireEvent.change(screen.getByLabelText("Filter history by state"), { target: { value: "failed" } });
  await waitFor(() => expect(last()).toMatchObject({ state: "failed", offset: 0 }));
  fireEvent.change(screen.getByLabelText("Sort history"), { target: { value: "series" } });
  await waitFor(() => expect(last()).toMatchObject({ sort: "series", descending: false }));
  fireEvent.click(screen.getByRole("button", { name: "Sort descending" }));
  await waitFor(() => expect(last().descending).toBe(true));
  fireEvent.change(screen.getByLabelText("Filter history by series or pattern"), { target: { value: " example v12 " } });
  await waitFor(() => expect(last().q).toBe("example v12"));
  await waitFor(() => expect(screen.getByRole("button", { name: "Next page" })).toBeTruthy());
});

it("shows the files imported, already owned and skipped without a confirmation flow", async () => {
  history();
  const summary = await screen.findByText("Files: 1 imported · 1 already owned · 1 skipped");
  const details = summary.closest("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle", { bubbles: true }));
  expect(screen.getByText("Example v12.cbz")).toBeTruthy();
  expect(screen.getByText("Example v01.cbz")).toBeTruthy();
  expect(screen.getByText(/No book or chapter number/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Confirm English|Choose files/ })).toBeNull();
});

it("keeps the last page visible when a refresh fails", async () => {
  history();
  await screen.findByRole("link", { name: "Alpha" });
  vi.mocked(api.history).mockRejectedValue(new Error("Database unavailable"));
  fireEvent.click(within(row("Alpha")).getByTitle("Remove from history"));
  expect(await screen.findByText(/History unavailable: Error: Database unavailable/)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Retry history" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "Beta" })).toBeTruthy();
});

it("lists blocklisted releases and removes one or all of them", async () => {
  const block = { info_hash: "a".repeat(40), protocol: "usenet", title: "Blocked pack", size_bytes: 512, indexer: "Example indexer", manga_id: "beta", manga_title: "Beta", reason: "Missing articles", created_at: "2026-01-01T00:00:00Z" };
  vi.mocked(api.releaseBlocklist).mockResolvedValue([block]);
  const unblock = vi.spyOn(api, "unblockRelease").mockResolvedValue(undefined);
  const clear = vi.spyOn(api, "clearReleaseBlocklist").mockResolvedValue({ removed: 1 });
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  history();
  expect(await screen.findByText("Missing articles")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Allow Blocked pack again" }));
  await waitFor(() => expect(unblock).toHaveBeenCalledWith(block.info_hash));
  const all = screen.getByRole("button", { name: "Clear blocklist (1)" }) as HTMLButtonElement;
  await waitFor(() => expect(all.disabled).toBe(false));
  fireEvent.click(all);
  expect(clear).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  vi.mocked(api.releaseBlocklist).mockResolvedValue([]);
  fireEvent.click(all);
  await waitFor(() => expect(screen.queryByText("Blocked pack")).toBeNull());
  expect(clear).toHaveBeenCalledOnce();
});

it("does not offer a chapter quality override for a torrent with a similar error", async () => {
  vi.mocked(api.history).mockResolvedValue(page(
    [{ ...job, message: "DegradedPagesError: chapter shorter than expected" }],
    [{ ...torrent, status: "failed", message: "DegradedPagesError: import rejected" }],
  ));
  history();
  await screen.findByRole("link", { name: "Beta" });
  expect(within(row("Beta")).queryByTitle(/Download anyway/)).toBeNull();
  expect(within(row("Alpha")).getByTitle(/Download anyway/)).toBeTruthy();
});

it("ignores a pending history response after unmount", async () => {
  let finish!: (value: HistoryPayload) => void;
  const pending = new Promise<HistoryPayload>((resolve) => { finish = resolve; });
  vi.mocked(api.history).mockReturnValue(pending);
  const { unmount } = history();
  unmount();
  await act(async () => { finish(page([], [torrent])); await pending; });
  expect(notify).not.toHaveBeenCalled();
  expect(screen.queryByRole("link", { name: "Beta" })).toBeNull();
});

it("imports a release refused for its language once the operator confirms it", async () => {
  const refused = { ...torrent, status: "failed", review_reason: "language" as const, message: "Import refused: OCR could not confirm the pages are English; confirm the language to import them." };
  vi.mocked(api.history).mockResolvedValue(page([], [refused]));
  const imported = vi.spyOn(api, "importTorrent").mockResolvedValue({ ...torrent, status: "imported" });
  history();
  await screen.findByRole("link", { name: "Beta" });
  fireEvent.click(within(row("Beta")).getByRole("button", { name: "Confirm the language and import" }));
  await waitFor(() => expect(imported).toHaveBeenCalledWith(7, { confirmLanguage: true }));
  await waitFor(() => expect(notify).toHaveBeenCalledWith("success", "Release imported."));
});

it("offers no language confirmation for other failures", async () => {
  vi.mocked(api.history).mockResolvedValue(page([], [{ ...torrent, status: "failed", review_reason: null }]));
  history();
  await screen.findByRole("link", { name: "Beta" });
  expect(within(row("Beta")).queryByRole("button", { name: "Confirm the language and import" })).toBeNull();
});
