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
