import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext, parseRoute } from "../components";
import { Description } from "../components/Description";
import type { DiscoverList, DiscoverTitle, Health, TitleDetails } from "../types";
import DiscoverPage from "./DiscoverPage";
import TitlePage from "./TitlePage";

const title = (number: number, extra: Partial<DiscoverTitle> = {}) => ({
  id: `mb:${number}`, external_id: String(number), title: `Work ${number}`, work_type: "Manga",
  status: "ongoing", authors: ["Example Author"], description: "", cover_url: null, in_library: false,
  library_manga_id: null, ...extra,
}) as DiscoverTitle;
const list = (...results: DiscoverTitle[]): DiscoverList => ({ results, unavailable: [] });

function mount(page: React.ReactNode, health: Partial<Health> = { discovery_enabled: true, search_languages: ["en"], default_language: "en" }) {
  const value = { health: health as Health, notify: vi.fn(), refreshJobs: vi.fn(async () => undefined), refreshHealth: vi.fn() };
  return render(<AppContext.Provider value={value}>{page}</AppContext.Provider>);
}

beforeEach(() => window.history.replaceState(null, "", "#/discover"));
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("routes the lists with their filters, and one title by its catalogue ID", () => {
  expect(parseRoute("#/discover?genre=horror")).toEqual({ page: "discover", filters: "genre=horror" });
  expect(parseRoute("#/discover/mb%3A377")).toEqual({ page: "title", id: "mb:377" });
});

it("asks nothing while discovery is off", () => {
  const discover = vi.spyOn(api, "discover");
  mount(<DiscoverPage initialFilters="" />, { discovery_enabled: false });
  expect(screen.getByText("Discovery is off")).toBeTruthy();
  expect(discover).not.toHaveBeenCalled();
});

it("shows four rows, filters them and keeps the filters in the address", async () => {
  const discover = vi.spyOn(api, "discover").mockImplementation(async (row) => {
    if (row === "trending") return list(title(1), title(2, { work_type: "Manhwa" }), title(3, { in_library: true, library_manga_id: "abc" }));
    if (row === "popular") return { results: [title(4, { id: "al:4", external_id: null })], unavailable: ["MangaBaka"] };
    if (row === "upcoming") return list(title(5, { next_volume: { number: "9", language: "en", release_date: "2027-01-05" } }));
    return list(title(6));
  });
  mount(<DiscoverPage initialFilters="genre=horror" />);
  const trending = within(await screen.findByRole("list", { name: "Trending" }));
  expect(trending.getAllByRole("listitem")).toHaveLength(3);
  expect(trending.getByRole("link", { name: "Open Work 3" }).getAttribute("href")).toBe("#/series/abc");
  expect(trending.getByRole("link", { name: /Work 1/ }).getAttribute("href")).toBe("#/discover/mb%3A1");
  expect(await screen.findByText("Volume 9 · Jan 5, 2027")).toBeTruthy();
  expect(discover).toHaveBeenCalledWith("genres/horror", expect.anything());

  // One catalogue is down: its titles stay, matched on their own page.
  expect(screen.getByRole("status").textContent).toContain("MangaBaka did not answer in time");
  expect(within(screen.getByRole("list", { name: "Popular" })).queryByRole("button")).toBeNull();

  fireEvent.change(screen.getByRole("combobox", { name: "Type" }), { target: { value: "Manga" } });
  fireEvent.click(screen.getByRole("checkbox", { name: "Hide titles in the library" }));
  expect(trending.getAllByRole("listitem")).toHaveLength(1);
  expect(window.location.hash).toBe("#/discover?type=Manga&genre=horror&owned=hide");

  fireEvent.change(screen.getByRole("combobox", { name: "Genre" }), { target: { value: "sports" } });
  await waitFor(() => expect(discover).toHaveBeenCalledWith("genres/sports", expect.anything()));
});

it("adds a title through the Add New dialog and then offers to open it", async () => {
  vi.spyOn(api, "discover").mockImplementation(async (row) => row === "trending" ? list(title(1)) : list());
  vi.spyOn(api, "previewManga").mockResolvedValue({} as never);
  const add = vi.spyOn(api, "addManga").mockResolvedValue({ id: "new" } as never);
  mount(<DiscoverPage initialFilters="" />);
  fireEvent.click(await screen.findByRole("button", { name: "Add Work 1" }));
  const confirm = await screen.findByRole("button", { name: "Add to library" });
  await waitFor(() => expect((confirm as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(confirm);
  expect((await screen.findByRole("link", { name: "Open Work 1" })).getAttribute("href")).toBe("#/series/new");
  expect(add).toHaveBeenCalledWith("mb:1", "catalogue", "en", "all", expect.anything());
});

it("shows a title outside the library with its volumes, relations and similar titles", async () => {
  const details = {
    ...title(377, { description: "A **bold** tale" }),
    creators: [{ name: "Example Author", role: "writer" }, { name: "Example Author", role: "artist" }],
    publishers: [], external_sources: [],
    volumes: [{ language: "en", edition: "", publisher: "Example Press", number: "1", release_date: "2003-09-02" }],
    relations: [title(8, { relation: "sequel" })],
  } as TitleDetails;
  const load = vi.spyOn(api, "discoverTitle").mockRejectedValueOnce(new Error("MangaBaka did not answer")).mockResolvedValue(details);
  const discover = vi.spyOn(api, "discover").mockResolvedValue(list(title(9)));
  mount(<TitlePage id="mb:377" />);
  expect((await screen.findByRole("alert")).textContent).toContain("MangaBaka did not answer");
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect((await screen.findByRole("heading", { level: 1 })).textContent).toContain("Work 377");
  expect(load).toHaveBeenCalledTimes(2);
  expect(screen.getByText("Example Author (Story, Art)")).toBeTruthy();
  expect(screen.getByText("bold").tagName).toBe("STRONG");
  expect(screen.getByText("Sep 2, 2003")).toBeTruthy();
  expect(within(screen.getByRole("list", { name: "Related titles" })).getByText("Sequel")).toBeTruthy();
  expect(await screen.findByRole("list", { name: "Similar titles" })).toBeTruthy();
  expect(discover).toHaveBeenCalledWith("titles/mb%3A377/similar", expect.anything());
  expect(screen.getByRole("button", { name: "Add Work 377" })).toBeTruthy();
});

it("renders a description from outside as text, with http links only", () => {
  const { container } = render(<Description text={"<img src=x onerror=alert(1)>\n\n[good](https://example.org) [bad](javascript:alert(1))"} />);
  expect(container.querySelector("img")).toBeNull();
  expect([...container.querySelectorAll("a")].map((link) => link.getAttribute("href"))).toEqual(["https://example.org"]);
  expect(container.querySelectorAll("p")).toHaveLength(2);
});
