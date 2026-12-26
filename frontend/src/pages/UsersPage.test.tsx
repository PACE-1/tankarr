import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import payloads from "../apiPayloads.json";
import { AppActionsContext } from "../components";
import type { UserList } from "../types";
import UsersPage from "./UsersPage";

const list = payloads.users as UserList;

beforeEach(() => { vi.spyOn(api, "requestRules").mockResolvedValue({ rules: {} }); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const renderPage = (notify = vi.fn()) => {
  render(
    <AppActionsContext.Provider value={{ notify, refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <UsersPage />
    </AppActionsContext.Provider>,
  );
  return notify;
};

it("changes and deletes another user, and offers neither for the first administrator", async () => {
  vi.spyOn(api, "users").mockResolvedValue(list);
  const update = vi.spyOn(api, "updateUser").mockResolvedValue(list.users[1]);
  const remove = vi.spyOn(api, "deleteUser").mockResolvedValue();
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  renderPage();

  const owner = within(await screen.findByRole("article", { name: "fixture-user" }));
  expect(owner.queryByRole("button")).toBeNull();
  expect(owner.queryByRole("combobox")).toBeNull();

  const user = within(screen.getByRole("article", { name: "fixture-requester" }));
  fireEvent.change(user.getByLabelText("Content limit"), { target: { value: "suggestive" } });
  await waitFor(() => expect(update).toHaveBeenLastCalledWith(2, { content_limit: "suggestive" }));
  await waitFor(() => expect((user.getByLabelText("Role") as HTMLSelectElement).disabled).toBe(false));
  fireEvent.change(user.getByLabelText("Role"), { target: { value: "admin" } });
  await waitFor(() => expect(update).toHaveBeenLastCalledWith(2, { role: "admin" }));

  await waitFor(() => expect((user.getByRole("button", { name: "Delete" }) as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(user.getByRole("button", { name: "Delete" }));
  expect(remove).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  fireEvent.click(user.getByRole("button", { name: "Delete" }));
  await waitFor(() => expect(remove).toHaveBeenCalledWith(2));
});

it("warns about automatic approval without a request limit", async () => {
  vi.spyOn(api, "users").mockResolvedValue(list);
  vi.mocked(api.requestRules).mockResolvedValue({ rules: { 2: { quota: null, quota_unit: "titles", quota_days: 30, auto_approve: false } } });
  renderPage();
  const trusted = await screen.findByLabelText("Approve requests automatically");
  expect(screen.queryByText(/Without a request limit/)).toBeNull();
  fireEvent.click(trusted);
  expect(screen.getByText(/Without a request limit/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Request limit (empty: none)"), { target: { value: "5" } });
  expect(screen.queryByText(/Without a request limit/)).toBeNull();
});

it("adds a requester by default and keeps the form when the server refuses", async () => {
  vi.spyOn(api, "users").mockResolvedValue({ ...list, users: [list.users[0]], login_skipped: true });
  const create = vi.spyOn(api, "createUser").mockRejectedValue(new Error("Another user has this name"));
  const notify = renderPage();
  expect(await screen.findByText(/Everybody let in that way is the first administrator/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Username"), { target: { value: "reader" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "fixture-password" } });
  fireEvent.click(screen.getByRole("button", { name: "Add user" }));
  await waitFor(() => expect(notify).toHaveBeenCalledWith("error", "Another user has this name"));
  expect(create).toHaveBeenCalledWith({ username: "reader", password: "fixture-password", role: "requester", content_limit: null });
  expect((screen.getByLabelText("Username") as HTMLInputElement).value).toBe("reader");
});

it("limits a requester and lets one in without asking", async () => {
  vi.spyOn(api, "users").mockResolvedValue(list);
  const rule = { quota: null, quota_unit: "titles" as const, quota_days: 30, auto_approve: false };
  vi.spyOn(api, "requestRules").mockResolvedValue({ rules: { 2: rule } });
  const save = vi.spyOn(api, "setRequestRule").mockResolvedValue(rule);
  renderPage();
  const user = within(await screen.findByRole("article", { name: "fixture-requester" }));
  fireEvent.change(user.getByLabelText("Request limit (empty: none)"), { target: { value: "0" } });
  fireEvent.change(user.getByLabelText("Counted in"), { target: { value: "volumes" } });
  fireEvent.click(user.getByLabelText("Approve requests automatically"));
  fireEvent.click(user.getByRole("button", { name: "Save request rules" }));
  await waitFor(() => expect(save).toHaveBeenCalledWith(2, { quota: 0, quota_unit: "volumes", quota_days: 30, auto_approve: true }));
});
