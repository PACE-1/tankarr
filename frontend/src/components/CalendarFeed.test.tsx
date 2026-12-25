import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppActionsContext } from "../components";
import { CalendarFeed } from "./CalendarFeed";

const actions = { refreshJobs: vi.fn(), refreshHealth: vi.fn(), notify: vi.fn() };
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("is off until asked for and can be turned off again", async () => {
  vi.spyOn(api, "calendarFeed").mockResolvedValue({ key: null });
  vi.spyOn(api, "renewCalendarFeed").mockResolvedValue({ key: "fixture-key" });
  vi.spyOn(api, "disableCalendarFeed").mockResolvedValue({ key: null });
  render(<AppActionsContext.Provider value={actions}><CalendarFeed /></AppActionsContext.Provider>);
  fireEvent.click(await screen.findByText("Create address"));
  expect((await screen.findByLabelText("Calendar feed address")).textContent).toMatch(/\/api\/calendar\.ics\?key=fixture-key$/);
  fireEvent.click(screen.getByText("Turn off"));
  expect(await screen.findByText("Create address")).toBeTruthy();
});
