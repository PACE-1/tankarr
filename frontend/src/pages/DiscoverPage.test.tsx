import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppContext, parseRoute } from "../components";
import { Description } from "../components/Description";
import type { DiscoverList, DiscoverTitle, Health, TitleDetails } from "../types";
import { activate, type Catalog } from "../i18n";
import italian from "../i18n/locales/it.json";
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

beforeEach(() => {
  window.history.replaceState(null, "", "#/discover");
  vi.spyOn(api, "recommendations").mockResolvedValue(list());
});
afterEach(async () => { cleanup(); vi.restoreAllMocks(); await activate("en"); });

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
    if (row === "popular") return { results: [title(4, { id: "al:4", external_id: null })], unavailable: ["MangaBaka"], unrated: 2 };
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
  expect(screen.getByRole("status").textContent).toContain("2 titles are hidden until their content rating is known. Try again in a minute.");
  const popular = within(screen.getByRole("list", { name: "Popular" }));
  expect(popular.queryByRole("button")).toBeNull();
  expect(popular.getByText("Not matched yet. Open the title first.")).toBeTruthy();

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

it("enters a row once with Tab and moves along it with the arrow keys", async () => {
  vi.spyOn(api, "discover").mockImplementation(async (row) =>
    row === "trending" ? list(title(1), title(2, { in_library: true, library_manga_id: "abc" }), title(3)) : list());
  mount(<DiscoverPage initialFilters="" />);
  const row = within(await screen.findByRole("list", { name: "Trending" }));
  const stops = () => [...row.getAllByRole("link"), ...row.getAllByRole("button")]
    .filter((control) => control.tabIndex === 0).map((control) => control.getAttribute("aria-label") ?? control.title);
  expect(stops()).toEqual(["Work 1", "Add Work 1"]);

  const press = (key: string) => fireEvent.keyDown(document.activeElement!, { key });
  act(() => row.getByRole("button", { name: "Add Work 1" }).focus());
  press("ArrowRight");
  expect(document.activeElement).toBe(row.getByRole("link", { name: "Open Work 2" }));
  expect(stops()).toEqual(["Work 2", "Open Work 2"]);
  press("End");
  expect(document.activeElement).toBe(row.getByRole("button", { name: "Add Work 3" }));
  press("ArrowRight");
  expect(document.activeElement).toBe(row.getByRole("button", { name: "Add Work 3" }));
  press("Home");
  expect(stops()).toEqual(["Work 1", "Add Work 1"]);

  // Filtering the active item away leaves the row reachable.
  press("End");
  fireEvent.click(screen.getByRole("checkbox", { name: "Hide titles in the library" }));
  expect(stops()).toEqual(["Work 3", "Add Work 3"]);
});

it("returns to the same filters, scroll positions and title", async () => {
  vi.spyOn(api, "discover").mockImplementation(async (row) => row === "trending" ? list(title(1), title(2)) : list());
  vi.spyOn(api, "discoverTitle").mockRejectedValue(new Error("down"));
  const first = mount(<main className="content"><DiscoverPage initialFilters="genre=horror" /></main>);
  const strip = await screen.findByRole("list", { name: "Trending" });
  strip.scrollLeft = 320;
  first.container.querySelector(".content")!.scrollTop = 150;
  fireEvent.click(within(strip).getByRole("link", { name: /Work 2/ }));
  const saved = window.history.state;
  first.unmount();

  // The title page links back to the filtered lists.
  window.history.replaceState(null, "", "#/discover/mb%3A2");
  const page = mount(<TitlePage id="mb:2" />);
  await screen.findByRole("alert");
  expect(screen.getByRole("link", { name: "Discover" }).getAttribute("href")).toBe("#/discover?genre=horror");
  page.unmount();

  window.history.replaceState(saved, "", "#/discover?genre=horror");
  const again = mount(<main className="content"><DiscoverPage initialFilters="genre=horror" /></main>);
  await waitFor(() => expect(again.container.querySelector(".content")!.scrollTop).toBe(150));
  const restored = screen.getByRole("list", { name: "Trending" });
  expect(restored.scrollLeft).toBe(320);
  expect(document.activeElement).toBe(within(restored).getByRole("link", { name: /Work 2/ }));
});

it("names status, genres and publishers in the interface's language, each publisher once", async () => {
  await activate("it", italian as Catalog);
  vi.spyOn(api, "discover").mockResolvedValue(list());
  vi.spyOn(api, "discoverTitle").mockResolvedValue({
    ...title(1, { genres: ["slice of life", "martial arts"] }), creators: [], external_sources: [], volumes: [], relations: [],
    publishers: [
      { name: "Example Press", type: "Other" }, { name: "Example Press", type: "Other" },
      { name: "First House", type: "Original" }, { name: "First House", type: "English" },
    ],
  } as TitleDetails);
  mount(<TitlePage id="mb:1" />);
  expect(await screen.findByText("In corso")).toBeTruthy();
  expect(screen.getByText("Vita quotidiana · Arti marziali")).toBeTruthy();
  expect(screen.getByText(/Example Press/).textContent).toContain("Example Press (Altro) · First House (Editore originale, Inglese)");
});

it("renders a description from outside as text, with http links only", () => {
  const { container } = render(<Description text={"<img src=x onerror=alert(1)>\n\n[good](https://example.org) [bad](javascript:alert(1))"} />);
  expect(container.querySelector("img")).toBeNull();
  expect([...container.querySelectorAll("a")].map((link) => link.getAttribute("href"))).toEqual(["https://example.org"]);
  expect(container.querySelectorAll("p")).toHaveLength(2);
});

it("says why a title is recommended, and hides one with a way back", async () => {
  vi.spyOn(api, "discover").mockResolvedValue(list());
  vi.spyOn(api, "recommendations").mockResolvedValue(list(
    title(1, { because: [{ manga_id: "a", title: "First" }, { manga_id: "b", title: "Second" }] }),
    title(2, { because: [{ manga_id: "a", title: "First" }] }),
  ));
  const dismiss = vi.spyOn(api, "dismissTitle").mockResolvedValue();
  mount(<DiscoverPage initialFilters="" />);
  const row = within(await screen.findByRole("list", { name: "Because you read" }));
  expect(row.getByText("Because you read First, Second")).toBeTruthy();
  fireEvent.click(row.getByRole("button", { name: "Do not suggest Work 1" }));
  const undo = await screen.findByRole("button", { name: "Undo" });
  expect(dismiss).toHaveBeenCalledWith("mb:1", true);
  await waitFor(() => expect(document.activeElement).toBe(undo));
  expect(row.queryByText("Because you read First, Second")).toBeNull();
  fireEvent.click(undo);
  expect(await screen.findByText("Because you read First, Second")).toBeTruthy();
  expect(dismiss).toHaveBeenLastCalledWith("mb:1", false);
});

it("opens the library for a malformed address instead of a blank app", () => {
  expect(parseRoute("#/series/%E0%A4%A")).toEqual({ page: "library" });
});
