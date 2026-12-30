import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import SystemPage from "./SystemPage";

afterEach(cleanup);

it("shows a failed status call with a retry instead of an endless spinner", async () => {
  const unavailable = () => Promise.reject(new Error("Unavailable"));
  vi.spyOn(api, "systemLogs").mockImplementation(unavailable);
  vi.spyOn(api, "systemLogTail").mockImplementation(unavailable);
  vi.spyOn(api, "systemTasks").mockImplementation(unavailable);
  vi.spyOn(api, "maintenanceStatus").mockImplementation(unavailable);
  vi.spyOn(api, "providersStatus").mockImplementation(unavailable);
  const status = vi.spyOn(api, "systemStatus").mockRejectedValue(new Error("Status database locked"));
  render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><SystemPage /></AppContext.Provider>);
  expect((await screen.findByRole("alert")).textContent).toContain("Status database locked");
  const retry = screen.getByRole("button", { name: "Retry system status" }) as HTMLButtonElement;
  await waitFor(() => expect(retry.disabled).toBe(false));
  fireEvent.click(retry);
  await waitFor(() => expect(status).toHaveBeenCalledTimes(2));
});

it("asks before a review grabs a release that the rules reject", async () => {
  const unavailable = () => Promise.reject(new Error("Unavailable"));
  vi.spyOn(api, "systemStatus").mockResolvedValue({
    version: "1", python: "3", platform: "test", started_at: "2026-01-01T00:00:00Z", database_path: "db", database_size: 1,
    storage: { data: {}, library: {} }, totals: {}, providers: [], library_alignment: null, komga_refresh: {},
    ntfy_configured: false, monitor: { wanted_search: {} }, metadata: { sources: [] }, torrents: {}, library: { available: true, root: "library" }, backups: [],
  } as unknown as Awaited<ReturnType<typeof api.systemStatus>>);
  vi.spyOn(api, "maintenanceStatus").mockImplementation(unavailable);
  vi.spyOn(api, "reviews").mockResolvedValue([{
    id: 7, manga_id: "m", manga_title: "Harbor", manga_cover_url: null, kind: "release", provider: "prowlarr",
    candidate_id: "x", title: "Harbor Choosing Sides 002", source_name: "Fixture Indexer", source_url: null,
    confidence: 0.6, reason: "another run of the title", created_at: "2026-01-01T00:00:00Z",
  }] as unknown as Awaited<ReturnType<typeof api.reviews>>);
  const accept = vi.spyOn(api, "acceptReview").mockResolvedValue({ review: 7, resolution: "accepted" });
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  render(<AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}><SystemPage /></AppContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Accept" }));
  expect(confirm.mock.lastCall?.[0]).toContain("“Harbor Choosing Sides 002” from Fixture Indexer");
  expect(confirm.mock.lastCall?.[0]).toContain("another run of the title");
  expect(accept).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: "Accept" }));
  await waitFor(() => expect(accept).toHaveBeenCalledWith(7));
});
