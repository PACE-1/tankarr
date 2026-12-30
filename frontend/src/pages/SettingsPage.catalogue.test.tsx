import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { SettingsPayload } from "../types";
import SettingsPage from "./SettingsPage";

function open(metadataEnabled: boolean) {
  vi.spyOn(api, "getSettings").mockResolvedValue({
    metadata_enabled: { value: metadataEnabled, secret: false, overridden: true },
  } as unknown as SettingsPayload);
  render(
    <AppContext.Provider value={{ health: null, notify: vi.fn(), refreshHealth: vi.fn(), refreshJobs: vi.fn() }}>
      <SettingsPage />
    </AppContext.Provider>,
  );
  return screen.findByRole<HTMLInputElement>("checkbox", { name: /MangaBaka/ });
}

beforeEach(() => {
  window.history.replaceState(null, "", "#/settings?tab=metadata");
  vi.spyOn(api, "apiKey").mockResolvedValue({ api_key: null } as never);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("a catalogue that was saved as off is shown as off and can be switched on", async () => {
  const save = vi.spyOn(api, "putSettings").mockResolvedValue({ applied: ["metadata_enabled"] } as never);
  const toggle = await open(false);
  expect(toggle.checked).toBe(false);
  expect(toggle.disabled).toBe(false);
  expect(screen.queryByText(/^(Enabled|Disabled)$/)).toBeNull();
  fireEvent.click(toggle);
  // The same label on and off.
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: /MangaBaka/ }).checked).toBe(true);
  fireEvent.click(await screen.findByRole("button", { name: /^Save/ }));
  await waitFor(() => expect(save).toHaveBeenCalledWith({ metadata_enabled: "true" }));
});

it("a catalogue that is on stays always on", async () => {
  const toggle = await open(true);
  expect(toggle.checked).toBe(true);
  expect(toggle.disabled).toBe(true);
});
