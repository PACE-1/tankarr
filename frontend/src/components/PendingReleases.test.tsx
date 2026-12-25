import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { TorrentDownload } from "../types";
import PendingReleases from "./PendingReleases";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("lists what waits and lets each release be grabbed or dropped", async () => {
  vi.spyOn(api, "pendingReleases").mockResolvedValue([
    { id: 7, manga_id: "m", manga_title: "Example", title: "Example v03", indexer: "Indexer", protocol: "torrent", volumes: [3], chapter: null, due_at: "2026-01-02T00:00:00Z" },
  ]);
  const grab = vi.spyOn(api, "grabPendingRelease").mockResolvedValue({} as TorrentDownload);
  const drop = vi.spyOn(api, "dropPendingRelease").mockResolvedValue();
  const onGrabbed = vi.fn();
  render(
    <AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <PendingReleases onGrabbed={onGrabbed} />
    </AppContext.Provider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Grab Example v03 now" }));
  await waitFor(() => expect(onGrabbed).toHaveBeenCalled());
  expect(grab).toHaveBeenCalledWith(7);
  const button = screen.getByRole("button", { name: "Drop Example v03" }) as HTMLButtonElement;
  await waitFor(() => expect(button.disabled).toBe(false));
  fireEvent.click(button);
  await waitFor(() => expect(drop).toHaveBeenCalledWith(7));
});
