import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppActionsContext } from "../components";
import type { CalendarEntry } from "../types";
import CalendarPage, { monthDays } from "./CalendarPage";

const actions = { refreshJobs: vi.fn(), refreshHealth: vi.fn(), notify: vi.fn() };
beforeEach(() => { vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-25T12:00:00Z") }); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers(); });

const entry = (volume: string, release_date: string, state: CalendarEntry["state"]): CalendarEntry =>
  ({ manga_id: "series-1", title: "Example Story", volume, language: "en", release_date, state });
const all = [entry("5", "2026-12-15", "imported"), entry("6", "2027-03-02", "announced")];

it("starts weeks on Monday and covers the whole month", () => {
  const days = monthDays("2026-12");
  expect(days[0]).toBe("2026-11-30");
  expect(days[days.length - 1]).toBe("2027-01-03");
  expect(monthDays("2027-02")).toHaveLength(28);
});

it("shows released books in the month and announced ones in the upcoming list", async () => {
  const calendar = vi.spyOn(api, "calendar").mockImplementation(async (start, end) =>
    all.filter((item) => item.release_date >= start && item.release_date <= end));
  vi.spyOn(api, "calendarFeed").mockResolvedValue({ key: null });
  render(<AppActionsContext.Provider value={actions}><CalendarPage /></AppActionsContext.Provider>);
  const grid = screen.getByRole("list", { name: "December 2026" });
  const book = await within(grid).findByRole("link");
  expect(book.textContent).toContain("Volume 5");
  expect(book.textContent).toContain("Imported");
  expect(book.getAttribute("href")).toBe("#/series/series-1");
  expect(screen.getByText("Mar 2, 2027")).toBeTruthy();
  expect(calendar).toHaveBeenCalledWith("2026-12-25", "2027-12-25", expect.anything());

  for (let step = 0; step < 3; step += 1) fireEvent.click(screen.getByRole("button", { name: "Next month" }));
  const march = screen.getByRole("list", { name: "March 2027" });
  expect((await within(march).findByRole("link")).textContent).toContain("Announced");
});

it("shows three books of a full day, the rest on request, and explains the colours", async () => {
  const busy = ["1", "2", "3", "4", "5"].map((volume) => entry(volume, "2026-12-15", "grabbed"));
  vi.spyOn(api, "calendar").mockResolvedValue(busy);
  vi.spyOn(api, "calendarFeed").mockResolvedValue({ key: null });
  render(<AppActionsContext.Provider value={actions}><CalendarPage /></AppActionsContext.Provider>);
  const grid = screen.getByRole("list", { name: "December 2026" });
  const more = await within(grid).findByRole("button", { name: "+2 more" });
  expect(within(grid).getAllByRole("link")).toHaveLength(3);
  fireEvent.click(more);
  expect(within(grid).getAllByRole("link")).toHaveLength(5);
  fireEvent.click(within(grid).getByRole("button", { name: "Show fewer" }));
  expect(within(grid).getAllByRole("link")).toHaveLength(3);
  expect(within(screen.getByRole("list", { name: "Legend" })).getAllByRole("listitem").map((item) => item.textContent))
    .toEqual(["Announced", "Released", "Wanted", "Grabbed", "Imported"]);
});
