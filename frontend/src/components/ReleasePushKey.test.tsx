import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext } from "../components";
import ReleasePushKey from "./ReleasePushKey";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("creates a key only when asked, and deletes it after a question", async () => {
  vi.spyOn(api, "releasePushKey").mockResolvedValue({ api_key: null });
  const create = vi.spyOn(api, "createReleasePushKey").mockResolvedValue({ api_key: "fixture-key" });
  const remove = vi.spyOn(api, "deleteReleasePushKey").mockResolvedValue();
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  render(
    <AppContext.Provider value={{ health: null, notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <ReleasePushKey />
    </AppContext.Provider>,
  );
  const button = screen.getByRole("button", { name: "Create key" }) as HTMLButtonElement;
  await waitFor(() => expect(button.disabled).toBe(false));
  expect(create).not.toHaveBeenCalled();
  fireEvent.click(button);
  expect(await screen.findByText("fixture-key")).toBeTruthy();
  expect(confirm).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Delete" }));
  expect(remove).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: "Delete" }));
  await screen.findByRole("button", { name: "Create key" });
  expect(remove).toHaveBeenCalledOnce();
});
