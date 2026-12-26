import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { appKeysApi } from "../appKeysApi";
import { AppActionsContext } from "../components";
import type { AppKey, AppKeyList } from "../types";
import AppKeys from "./AppKeys";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const key: AppKey = { id: 3, name: "Phone", scopes: ["reading"], created_at: "2026-01-01T00:00:00+00:00", username: "reader", own: true };

it("offers the allowed scopes, shows a new key once and deletes after a question", async () => {
  let list: AppKeyList = { keys: [], scopes: ["reading", "requests"], sign_in_days: 30 };
  vi.spyOn(appKeysApi, "list").mockImplementation(async () => list);
  const create = vi.spyOn(appKeysApi, "create").mockImplementation(async () => {
    list = { ...list, keys: [key] };
    return { ...key, key: "tk_fixture" };
  });
  const remove = vi.spyOn(appKeysApi, "remove").mockImplementation(async () => { list = { ...list, keys: [] }; });
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  render(
    <AppActionsContext.Provider value={{ notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <AppKeys />
    </AppActionsContext.Provider>,
  );
  const button = await screen.findByRole("button", { name: "Create key" }) as HTMLButtonElement;
  expect(screen.getAllByRole("checkbox")).toHaveLength(2);
  expect(screen.getByText(/work for 30 days after your last sign-in/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Application"), { target: { value: "Phone" } });
  expect(button.disabled).toBe(true);
  fireEvent.click(screen.getByLabelText(/^Reading/));
  fireEvent.click(button);
  expect(await screen.findByText("tk_fixture")).toBeTruthy();
  expect(create).toHaveBeenCalledWith("Phone", ["reading"]);

  const discard = await screen.findByRole("button", { name: "Delete key Phone" });
  fireEvent.click(discard);
  expect(remove).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  await waitFor(() => expect((discard as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(discard);
  await waitFor(() => expect(remove).toHaveBeenCalledWith(3));
  expect(screen.queryByText("tk_fixture")).toBeNull();
});
