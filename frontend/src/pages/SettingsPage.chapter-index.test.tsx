import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { SettingsPayload } from "../types";
import SettingsPage from "./SettingsPage";

beforeEach(() => {
  window.history.replaceState(null, "", "#/settings?tab=reader");
  vi.spyOn(api, "apiKey").mockResolvedValue({ api_key: null } as never);
  vi.spyOn(api, "getSettings").mockResolvedValue({
    reader_auto_index: { value: true, source: "default", editable: true },
  } as unknown as SettingsPayload);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("counts books without chapters among the indexed ones", async () => {
  vi.spyOn(api, "readerIndex").mockResolvedValue({ total: 20, indexed: 12, single: 5, pending: 2, review: [{ id: "a", series: "Example", volume: "1", suggested: false }] });
  render(
    <AppContext.Provider value={{ health: null, notify: vi.fn(), refreshHealth: vi.fn(), refreshJobs: vi.fn() }}>
      <SettingsPage />
    </AppContext.Provider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Chapter index" }));
  const status = await screen.findByText(/Indexed volumes/);
  expect(status.textContent).toBe("Indexed volumes 17 / 20 (No chapters 5) · Pending 2 · Review required 1");
});
