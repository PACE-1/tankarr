import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import type { SettingsPayload } from "../types";
import SettingsPage from "./SettingsPage";

vi.mock("../components/AppKeys", () => ({ default: () => null }));
vi.mock("../components/ReleasePushKey", () => ({ default: () => null }));

const MASK = "••••••••";

beforeEach(() => {
  window.history.replaceState(null, "", "#/settings?tab=security");
  vi.spyOn(api, "apiKey").mockResolvedValue({ api_key: null } as never);
  vi.spyOn(api, "getSettings").mockResolvedValue({
    auth_password: { value: MASK, secret: true, overridden: true },
  } as unknown as SettingsPayload);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

async function open() {
  const save = vi.spyOn(api, "putSettings").mockResolvedValue({ applied: [] } as never);
  render(
    <AppContext.Provider value={{ health: null, notify: vi.fn(), refreshHealth: vi.fn(), refreshJobs: vi.fn() }}>
      <SettingsPage />
    </AppContext.Provider>,
  );
  const field = await screen.findByLabelText<HTMLInputElement>("Password");
  // The save bar is there only while something has changed.
  const saveButton = () => screen.queryByRole<HTMLButtonElement>("button", { name: "Save Changes" });
  return { save, field, saveButton };
}

it("shows a saved password as an empty field and saves only what was typed", async () => {
  const { save, field, saveButton } = await open();
  expect(field.value).toBe("");
  expect(field.placeholder).toBe("Saved");
  fireEvent.change(field, { target: { value: "fixture-password" } });
  fireEvent.click(saveButton()!);
  await waitFor(() => expect(save).toHaveBeenCalledWith({ auth_password: "fixture-password" }));
});

it("keeps the saved password when the typed text is erased, and removes it only on request", async () => {
  const { save, field, saveButton } = await open();
  fireEvent.change(field, { target: { value: "f" } });
  expect(saveButton()?.disabled).toBe(false);
  fireEvent.change(field, { target: { value: "" } });
  expect(saveButton()).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Remove saved value" }));
  expect(field.placeholder).toBe("Removed when you save");
  fireEvent.click(screen.getByRole("button", { name: "Keep saved value" }));
  expect(saveButton()).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Remove saved value" }));
  fireEvent.click(saveButton()!);
  await waitFor(() => expect(save).toHaveBeenCalledWith({ auth_password: "" }));
});
