import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { TorrentDownload } from "../types";
import ActivityPage from "./ActivityPage";

const release: TorrentDownload = {
  id: 7, manga_id: "series-one", manga_title: "Example series", manga_cover_url: null,
  manga_source_name: null, title: "Example release", status: "completed", imported_paths: [],
  progress: 1, size_bytes: 512, source: "prowlarr", protocol: "torrent", message: "Downloaded",
  source_id: "fixture-release", info_hash: "fixture-hash", language: "en", category: "manga",
  indexer: null, seeders: 1, leechers: 0, trusted: false, remake: false, volume_hint: null,
  chapter_hint: null, publish_at: null, source_url: "", qbit_state: null, content_path: null,
  language_evidence: {}, client_url: null, review_reason: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
};
const notify = vi.fn();
beforeEach(() => {
  notify.mockReset();
  vi.spyOn(api, "jobsSummary").mockResolvedValue({ active: 0, counts: {}, series: [] });
  vi.spyOn(api, "jobs").mockResolvedValue([]);
  vi.spyOn(api, "torrents").mockResolvedValue([release]);
  vi.spyOn(api, "foreignTorrents").mockResolvedValue([]);
  vi.spyOn(api, "pendingReleases").mockResolvedValue([]);
});
afterEach(cleanup);

function activity() {
  render(<AppContext.Provider value={{ health: null, notify, refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><ActivityPage /></AppContext.Provider>);
}

it.each(["language", "content"] as const)("does not ask the operator to decide a release's %s review", async (reason) => {
  vi.mocked(api.torrents).mockResolvedValue([{ ...release, review_reason: reason }]);
  activity();
  await screen.findByRole("link", { name: "Example series" });
  fireEvent.click(screen.getByTitle("Show items"));
  expect(screen.queryByRole("button", { name: "Confirm English" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Choose files" })).toBeNull();
  expect(screen.queryByRole("option", { name: /Needs review/ })).toBeNull();
  expect(screen.getByTitle("Import now")).toBeTruthy();
});

it("does not present legacy review downloads as active decisions", async () => {
  vi.mocked(api.torrents).mockResolvedValue([{ ...release, status: "review", review_reason: "content" }]);
  activity();
  await screen.findByText("The queue is empty");
  expect(screen.queryByRole("button", { name: "Choose files" })).toBeNull();
  expect(screen.queryByRole("option", { name: /Needs review/ })).toBeNull();
});

it("reports a rejected import as a failure and keeps staging removal explicit", async () => {
  vi.spyOn(api, "importTorrent").mockResolvedValue({ ...release, status: "failed", message: "No unambiguous edition found; staging retained." });
  vi.spyOn(api, "discardTorrent").mockResolvedValue({ id: 7, discarded: true, torrent_files_deleted: true });
  vi.spyOn(window, "confirm").mockReturnValue(false);
  activity();
  await screen.findByRole("link", { name: "Example series" });
  fireEvent.click(screen.getByTitle("Show items"));
  fireEvent.click(screen.getByTitle("Import now"));
  await waitFor(() => expect(notify).toHaveBeenCalledWith("error", "No unambiguous edition found; staging retained."));
  fireEvent.click(screen.getByTitle("Remove release and staging files"));
  expect(window.confirm).toHaveBeenCalledTimes(1);
  expect(api.discardTorrent).not.toHaveBeenCalled();
});

it("asks only for open releases, on every page, so an old one stays listed", async () => {
  const newer = Array.from({ length: 500 }, (_, index) => ({ ...release, id: 1000 - index, manga_id: "newer", manga_title: "Newer series" }));
  const torrents = vi.mocked(api.torrents).mockImplementation(async (_manga, _statuses, _limit, _signal, beforeId) => beforeId ? [release] : newer);
  activity();
  expect(await screen.findByRole("link", { name: "Example series" })).toBeTruthy();
  expect(torrents.mock.calls[0][1]).toEqual(["adding", "queued", "downloading", "checking", "completed", "importing"]);
  expect(torrents.mock.calls[1][4]).toBe(501);
});

it("selects and removes only the downloads the filter shows", async () => {
  vi.mocked(api.torrents).mockResolvedValue([release, { ...release, id: 8, manga_id: "series-two", manga_title: "Hidden series", title: "Other release" }]);
  const discard = vi.spyOn(api, "discardTorrent").mockResolvedValue({ id: 7, discarded: true, torrent_files_deleted: true });
  discard.mockClear();
  activity();
  await screen.findByRole("link", { name: "Hidden series" });
  // Selected before the filter is set: hiding a download also deselects it.
  fireEvent.click(screen.getByRole("button", { name: "Select all" }));
  expect(screen.getByRole("button", { name: "Remove selected (2)" })).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Filter activity by series or pattern"), { target: { value: "Example" } });
  await waitFor(() => expect(screen.queryByRole("link", { name: "Hidden series" })).toBeNull());
  fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
  fireEvent.click(screen.getByRole("button", { name: "Select all" }));
  fireEvent.click(screen.getByRole("button", { name: "Remove selected (1)" }));
  const buttons = await screen.findAllByRole("button", { name: /^Remove/ });
  fireEvent.click(buttons.at(-1)!);
  await waitFor(() => expect(discard).toHaveBeenCalled());
  expect(discard.mock.calls.map(([id]) => id)).toEqual([7]);
});

it("calls a comic download an issue", async () => {
  vi.mocked(api.torrents).mockResolvedValue([{ ...release, status: "downloading", chapter_hint: "1", manga_is_comic: true }]);
  activity();
  await screen.findByRole("link", { name: "Example series" });
  fireEvent.click(screen.getByTitle("Show items"));
  expect(screen.getAllByText("Issue #1").length).toBeGreaterThan(0);
  expect(screen.queryByText("Chapter 1")).toBeNull();
});
