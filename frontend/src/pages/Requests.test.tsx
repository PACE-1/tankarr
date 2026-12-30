import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppActionsContext, AppContext, parseRoute } from "../components";
import { RequestOptionsContext } from "../components/RequestDialog";
import { formatVolumes, parseVolumes } from "../requestText";
import RequesterApp from "../RequesterApp";
import type { AuthStatus, Health, Manga, MangaSummary, ReaderLink, RequestGroup, RequestOptions, TitleRequest } from "../types";
import AddPage from "./AddPage";
import MyRequestsPage from "./MyRequestsPage";
import RequesterSeriesPage from "./RequesterSeriesPage";
import RequestsPage from "./RequestsPage";

const options: RequestOptions = { languages: ["en", "it"], default_language: "en", discovery_enabled: false, quota: null };
const asked = (extra: Partial<TitleRequest> = {}): TitleRequest => ({
  id: 1, title_id: "mb:1", title: "Work 1", cover_url: null, authors: [], work_type: "Manga", year: 2020,
  scope: "all", volumes: [], language: "en", note: "", state: "pending", removed: false, open: true, reason: "",
  library_manga_id: null, created_at: "2026-01-01T00:00:00Z", decided_at: null, ...extra,
});
const work = (number: number, extra: Partial<MangaSummary> = {}) => ({
  id: `mb:${number}`, external_id: String(number), title: `Work ${number}`, authors: [], description: "",
  cover_url: null, in_library: false, library_manga_id: null, title_state: null, volume_count: 9, ...extra,
}) as MangaSummary;

const notify = vi.fn();
const refreshHealth = vi.fn(async () => undefined);
function mount(page: React.ReactNode, requester: RequestOptions | null = options) {
  const actions = { notify, refreshHealth, refreshJobs: vi.fn(async () => undefined) };
  const health = requester ? null : { search_languages: ["en", "it"], default_language: "en" } as Health;
  return render(
    <AppContext.Provider value={{ ...actions, health }}>
      <AppActionsContext.Provider value={actions}>
        <RequestOptionsContext.Provider value={requester}>{page}</RequestOptionsContext.Provider>
      </AppActionsContext.Provider>
    </AppContext.Provider>,
  );
}

beforeEach(() => {
  notify.mockClear();
  refreshHealth.mockClear();
  vi.spyOn(api, "requestOptions").mockResolvedValue(options);
  vi.spyOn(api, "readingList").mockResolvedValue({ list: null });
  vi.spyOn(api, "personalNotifications").mockResolvedValue({ enabled: false, ntfy_server: null, channels: [] });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); window.location.hash = ""; });

it("reads and writes lists of volumes", () => {
  expect(parseVolumes("1-3, 7 , 2")).toEqual([1, 2, 3, 7]);
  expect(parseVolumes("4 – 5;9")).toEqual([4, 5, 9]);
  expect(parseVolumes("")).toEqual([]);
  for (const wrong of ["0", "3-1", "x", "1.5", "1-9999"]) expect(parseVolumes(wrong)).toBeNull();
  expect(formatVolumes([1, 2, 3, 7])).toBe("1-3, 7");
});

it("gives each search result one state, and sends a request for volumes", async () => {
  vi.spyOn(api, "search").mockResolvedValue({
    results: [
      work(1),
      work(2, { title_state: "pending" }),
      work(3, { title_state: "available", in_library: true, library_manga_id: "three" }),
      work(4, { title_state: "partly_available", in_library: true, library_manga_id: "four" }),
    ],
    errors: [], releases: [], release_matches: {},
  } as never);
  const create = vi.spyOn(api, "createRequest").mockResolvedValue(asked());
  mount(<AddPage initialQuery="work" />);
  await screen.findByRole("button", { name: "Request Work 1" });
  expect(screen.getByText("Requested")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Request Work 2" })).toBeNull();
  expect(screen.getByText("Available")).toBeTruthy();
  expect(screen.getByRole("link", { name: "Open Work 3" }).getAttribute("href")).toBe("#/series/three");
  expect(screen.queryByRole("button", { name: "Request more of Work 3" })).toBeNull();
  expect(screen.getByRole("button", { name: "Request more of Work 4" })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Request Work 1" }));
  const dialog = within(screen.getByRole("dialog"));
  const send = dialog.getByRole("button", { name: "Send request" }) as HTMLButtonElement;
  fireEvent.click(dialog.getByRole("button", { name: /Single volumes/ }));
  expect(send.disabled).toBe(true);
  fireEvent.change(dialog.getByRole("textbox", { name: "Volumes" }), { target: { value: "2-3" } });
  fireEvent.change(dialog.getByRole("combobox", { name: "Reading language" }), { target: { value: "it" } });
  fireEvent.change(dialog.getByRole("textbox", { name: /Note/ }), { target: { value: "please" } });
  fireEvent.click(send);
  await waitFor(() => expect(screen.getAllByText("Requested")).toHaveLength(2));
  expect(create).toHaveBeenCalledWith({ title_id: "mb:1", scope: "volumes", volumes: [2, 3], language: "it", note: "please" });
});

it("offers to repeat a search that failed, and keeps the search in the address", async () => {
  const search = vi.spyOn(api, "search").mockRejectedValueOnce(new Error("The catalogue search failed"));
  search.mockResolvedValue({ results: [work(1, { status: "ended", genres: ["Slice of Life"] })], errors: [], releases: [], release_matches: {} } as never);
  mount(<AddPage initialQuery="work" />);
  const failure = within(await screen.findByRole("alert"));
  expect(failure.getByText("The catalogue search failed")).toBeTruthy();
  expect(screen.queryByText("Type a title in any language.")).toBeNull();
  fireEvent.click(failure.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Ended")).toBeTruthy();
  expect(screen.getByText(/Slice of Life/)).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(search.mock.calls.map(([term]) => term)).toEqual(["work", "work"]);

  fireEvent.change(screen.getByRole("searchbox"), { target: { value: " other & more " } });
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(parseRoute(window.location.hash)).toEqual({ page: "add", query: "other & more" });
});

it("shows my requests with their answers, and withdraws an open one", async () => {
  const list = vi.spyOn(api, "myRequests").mockResolvedValue({
    requests: [
      asked(),
      asked({ id: 2, title: "Work 2", state: "declined", open: false, reason: "<b>Not</b> now" }),
      asked({ id: 3, title: "Work 3", state: "partly_available", open: false, library_manga_id: "three" }),
      asked({ id: 4, title: "Work 4", state: "failed", open: false, removed: true }),
    ],
  });
  const withdraw = vi.spyOn(api, "withdrawRequest").mockResolvedValue(undefined);
  mount(<MyRequestsPage />);
  expect(await screen.findByText("Answer: <b>Not</b> now")).toBeTruthy();
  expect(screen.getByRole("link", { name: "Open Work 3" })).toBeTruthy();
  expect(screen.getByText(/no longer in the library/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Withdraw the request for Work 1" }));
  await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
  expect(withdraw.mock.calls).toEqual([[1]]);
});

const group = (extra: Partial<RequestGroup> = {}): RequestGroup => ({
  title_id: "mb:1", external_id: "1", title: "Work 1", cover_url: null, authors: [], work_type: "Manga", year: 2020,
  volume_count: 9, library_manga_id: null, monitor_mode: "none", volumes: [1, 2],
  requests: [
    { ...asked({ id: 5, scope: "volumes", volumes: [1] }), username: "reader" },
    { ...asked({ id: 6, scope: "volumes", volumes: [2], note: "please" }), username: "second" },
  ],
  ...extra,
});

it("approves with changed monitoring and quality through the Add dialog", async () => {
  vi.spyOn(api, "requestQueue").mockResolvedValue({ open: [group()], answered: [] });
  vi.spyOn(api, "previewManga").mockResolvedValue({} as never);
  vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [] } as never);
  vi.spyOn(api, "qualityProfiles").mockResolvedValue([{ id: 3, name: "Books" }] as never);
  const approve = vi.spyOn(api, "approveRequests").mockResolvedValue({ library_manga_id: "one" });
  mount(<RequestsPage />, null);
  fireEvent.click(await screen.findByRole("button", { name: "Approve Work 1" }));
  const dialog = within(screen.getByRole("dialog"));
  expect((dialog.getByRole("textbox", { name: "Single volumes to follow as well" }) as HTMLInputElement).value).toBe("1-2");
  fireEvent.click(dialog.getByRole("button", { name: /Future chapters/ }));
  fireEvent.change(await dialog.findByRole("combobox", { name: "Quality profile" }), { target: { value: "3" } });
  const confirm = dialog.getByRole("button", { name: "Approve" }) as HTMLButtonElement;
  await waitFor(() => expect(confirm.disabled).toBe(false));
  fireEvent.click(confirm);
  await waitFor(() => expect(refreshHealth).toHaveBeenCalled());
  expect(approve).toHaveBeenCalledWith("1", {
    request_ids: [5, 6], language: "en", monitor_mode: "future", volumes: [1, 2],
    series_unit: "volumes", quality_profile_id: 3, library_root: null,
  });
});

it("leaves an approval that somebody else made needless", async () => {
  const queue = vi.spyOn(api, "requestQueue").mockResolvedValue({ open: [group()], answered: [] });
  vi.spyOn(api, "previewManga").mockResolvedValue({} as never);
  vi.spyOn(api, "libraryRoots").mockResolvedValue({ roots: [] } as never);
  vi.spyOn(api, "qualityProfiles").mockResolvedValue([]);
  vi.spyOn(api, "approveRequests").mockRejectedValue(new Error("These requests were already answered"));
  mount(<RequestsPage />, null);
  fireEvent.click(await screen.findByRole("button", { name: "Approve Work 1" }));
  const confirm = within(screen.getByRole("dialog")).getByRole("button", { name: "Approve" }) as HTMLButtonElement;
  await waitFor(() => expect(confirm.disabled).toBe(false));
  // While a request is open, another choice in the dialog can still work.
  fireEvent.click(confirm);
  await waitFor(() => expect(queue).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(confirm.disabled).toBe(false));
  queue.mockResolvedValue({ open: [], answered: [] });
  fireEvent.click(confirm);
  expect(await screen.findByText("No open requests")).toBeTruthy();
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it("extends a series in the library, and declines with a reason", async () => {
  vi.spyOn(api, "requestQueue").mockResolvedValue({ open: [group({ library_manga_id: "one" })], answered: [] });
  vi.spyOn(api, "previewManga").mockResolvedValue({} as never);
  vi.spyOn(api, "qualityProfiles").mockResolvedValue([]);
  const approve = vi.spyOn(api, "approveRequests").mockResolvedValue({ library_manga_id: "one" });
  const decline = vi.spyOn(api, "declineRequests").mockResolvedValue({ declined: 2 });
  mount(<RequestsPage />, null);
  fireEvent.click(await screen.findByRole("button", { name: "Approve Work 1" }));
  expect(screen.queryByRole("combobox", { name: "Reading language" })).toBeNull();
  const confirm = within(screen.getByRole("dialog")).getByRole("button", { name: "Approve" }) as HTMLButtonElement;
  await waitFor(() => expect(confirm.disabled).toBe(false));
  fireEvent.click(confirm);
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(approve).toHaveBeenCalledWith("1", { request_ids: [5, 6], monitor_mode: undefined, volumes: [1, 2], quality_profile_id: null });

  fireEvent.click(screen.getByRole("button", { name: "Decline Work 1" }));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Too long" } });
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Decline" }));
  await waitFor(() => expect(decline).toHaveBeenCalledWith("1", [5, 6], "Too long"));
});

it("offers a requester only their pages, with a menu on a phone", async () => {
  vi.spyOn(api, "requestOptions").mockResolvedValue({ ...options, discovery_enabled: true });
  vi.spyOn(api, "myRequests").mockResolvedValue({ requests: [] });
  vi.spyOn(api, "library").mockResolvedValue([]);
  window.location.hash = "#/requests";
  render(<RequesterApp authentication={{ configured: true, method: "forms", username: "reader" } as AuthStatus} onLogout={async () => undefined} />);
  expect(await screen.findByText("No requests yet")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Open navigation" }));
  const menu = within(screen.getByRole("navigation", { name: "Mobile navigation" }));
  await menu.findByRole("link", { name: "Discover" });
  expect(menu.getAllByRole("link").map((link) => link.textContent)).toEqual(["Comics", "Find a title", "Discover", "My requests", "Bookmarks", "App keys"]);
  expect(menu.getByRole("link", { name: "My requests" }).getAttribute("aria-current")).toBe("page");
  act(() => { window.location.hash = "#/users"; });
  await waitFor(() => expect(screen.queryByText("No requests yet")).toBeNull());
  expect(screen.queryByText("Users")).toBeNull();
});

it("shows what is left of a limit, and offers personal notifications when they are allowed", async () => {
  vi.spyOn(api, "myRequests").mockResolvedValue({ requests: [] });
  vi.spyOn(api, "requestOptions").mockResolvedValue({ ...options, quota: { limit: 5, unit: "volumes", days: 7, left: 2 } });
  const channels = {
    enabled: true, ntfy_server: "https://ntfy.example",
    channels: [
      { channel: "ntfy" as const, configured: false, hint: null, events: ["approved" as const, "declined" as const] },
      { channel: "discord" as const, configured: true, hint: "\u20261234", events: [] },
    ],
  };
  vi.spyOn(api, "personalNotifications").mockResolvedValue(channels);
  const save = vi.spyOn(api, "setPersonalChannel").mockResolvedValue(channels);
  const test = vi.spyOn(api, "testPersonalChannel").mockResolvedValue({ ok: false });
  mount(<MyRequestsPage />);
  expect((await screen.findByText(/You can still request 2 of 5 volumes/)).textContent).toContain("last 7 days");

  const ntfy = within(await screen.findByRole("form", { name: "ntfy" }));
  expect(ntfy.getByText(/https:\/\/ntfy.example/)).toBeTruthy();
  expect((ntfy.getByRole("button", { name: "Save" }) as HTMLButtonElement).disabled).toBe(true);
  expect(ntfy.queryByRole("button", { name: "Remove" })).toBeNull();
  fireEvent.change(ntfy.getByLabelText("Topic"), { target: { value: " my-own-topic " } });
  fireEvent.click(ntfy.getByLabelText("A request is approved"));
  fireEvent.click(ntfy.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(save).toHaveBeenCalledWith("ntfy", "my-own-topic", ["declined"]));

  const discord = within(screen.getByRole("form", { name: "Discord" }));
  fireEvent.click(discord.getByRole("button", { name: "Send test" }));
  await waitFor(() => expect(notify).toHaveBeenCalledWith("error", "Discord did not accept the test."));
  expect(test).toHaveBeenCalledWith("discord");
  await waitFor(() => expect((discord.getByRole("button", { name: "Remove" }) as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(discord.getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(save).toHaveBeenLastCalledWith("discord", "", []));
});

it("links and removes an AniList list", async () => {
  vi.spyOn(api, "myRequests").mockResolvedValue({ requests: [] });
  const linked = { username: "example", last_run_at: "2026-01-01T00:00:00Z", error: null, requested: 1, waiting: 4 };
  const link = vi.spyOn(api, "linkReadingList").mockResolvedValue({ list: linked });
  const unlink = vi.spyOn(api, "unlinkReadingList").mockResolvedValue();
  mount(<MyRequestsPage />);
  fireEvent.change(await screen.findByLabelText("AniList user name"), { target: { value: " example " } });
  fireEvent.click(screen.getByRole("button", { name: "Use this list" }));
  expect(await screen.findByText("1 title requested. 4 titles wait.")).toBeTruthy();
  expect(link).toHaveBeenCalledWith("example");
  fireEvent.click(screen.getByRole("button", { name: "Remove list" }));
  expect(await screen.findByLabelText("AniList user name")).toBeTruthy();
  expect(unlink).toHaveBeenCalled();
});

it("warns before approval when the library has the title in another language", async () => {
  const requests = [
    { ...asked({ id: 5, language: "fr" }), username: "reader" },
    { ...asked({ id: 6, language: "en" }), username: "second" },
  ];
  vi.spyOn(api, "requestQueue").mockResolvedValue({ open: [group({ library: { manga_id: "one", language: "en" }, requests })], answered: [] });
  mount(<RequestsPage />, null);
  expect(await screen.findAllByText(/In the library in English, asked for French\./)).toHaveLength(1);
  expect(screen.getByRole("link", { name: "Open series" }).getAttribute("href")).toBe("#/series/one");
});

const book = (number: number, volume: string | null) => ({
  chapter_id: `c${number}`, book_id: `c${number}`, label: `Chapter ${number}`, unit: "chapter" as const, volume, url: `#/reader/c${number}`,
});
const reader = (extra: Partial<ReaderLink> = {}) => ({
  reader: "tankarr" as const, configured: true, available: true, title_id: "mb:1",
  books: [book(1, "1"), book(2, "1"), book(3, "2"), book(4, "2"), book(5, null)], bookmark: null, ...extra,
});
const owned = { id: "one", title: "Work 1", authors: [], preferred_language: "en", status: "ongoing" } as unknown as Manga;

it("starts a requester's series with Continue, groups by volume and dims what is read", async () => {
  vi.spyOn(api, "manga").mockResolvedValue(owned);
  vi.spyOn(api, "readerLink").mockResolvedValue(reader({
    bookmark: { chapter_id: "c4", page_index: 2, label: "Chapter 4", url: "#/reader/c4?page=3" },
  }));
  const create = vi.spyOn(api, "createRequest").mockResolvedValue(asked());
  mount(<RequesterSeriesPage id="one" />);
  expect((await screen.findByRole("link", { name: "Continue reading" })).getAttribute("href")).toBe("#/reader/c4?page=3");
  const groups = [...document.querySelectorAll<HTMLDetailsElement>("details.requester-group")];
  expect(groups.map((node) => [node.querySelector("strong")!.textContent, node.open])).toEqual([["Volume 1", false], ["Volume 2", true], ["Chapters", false]]);
  expect(groups[0].textContent).toContain("2 of 2 read");
  expect([...document.querySelectorAll(".book-read")].map((node) => node.getAttribute("href"))).toEqual(["#/reader/c1", "#/reader/c2", "#/reader/c3"]);
  expect(document.querySelector('[aria-current="true"]')?.textContent).toContain("Chapter 4");

  fireEvent.click(screen.getByRole("button", { name: "Request more" }));
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Send request" }));
  await waitFor(() => expect(create).toHaveBeenCalledWith(expect.objectContaining({ title_id: "mb:1", scope: "all" })));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it("offers the first book without a bookmark, and splits a long run without volumes", async () => {
  vi.spyOn(api, "manga").mockResolvedValue(owned);
  vi.spyOn(api, "readerLink").mockResolvedValue(reader({ title_id: null, books: Array.from({ length: 51 }, (_, index) => book(index + 1, null)) }));
  mount(<RequesterSeriesPage id="one" />);
  expect((await screen.findByRole("link", { name: "Start reading" })).getAttribute("href")).toBe("#/reader/c1");
  expect([...document.querySelectorAll("details strong")].map((node) => node.textContent)).toEqual(["Chapter 1 – Chapter 25", "Chapter 26 – Chapter 50", "Chapter 51"]);
  expect(document.querySelector(".book-read")).toBeNull();
  // A series the catalogue does not know cannot be asked for.
  expect(screen.queryByRole("button", { name: "Request more" })).toBeNull();
});

it("approves a comic as a whole run, and warns about a namesake", async () => {
  const group = {
    title_id: "cv:2", external_id: "cv:2", title: "Secret Wars (2015)", cover_url: null, authors: [], work_type: "Comic", year: 2015,
    volume_count: null, chapter_count: 5, publisher: "Marvel", namesake: true, library_manga_id: null, monitor_mode: "none", volumes: [],
    requests: [{ ...asked({ id: 7, title_id: "cv:2" }), username: "reader" }],
  } as RequestGroup;
  vi.spyOn(api, "requestQueue").mockResolvedValue({ open: [group], answered: [] });
  vi.spyOn(api, "qualityProfiles").mockResolvedValue([]);
  const preview = vi.spyOn(api, "previewManga");
  const approve = vi.spyOn(api, "approveRequests").mockResolvedValue({ library_manga_id: "one" });
  mount(<RequestsPage />, null);
  expect(await screen.findByText(/Marvel · 5 issues/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Approve Secret Wars (2015)" }));
  const dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByText(/another run with this name and year/)).toBeTruthy();
  expect(dialog.queryByRole("button", { name: /Future/ })).toBeNull();
  expect(dialog.queryByLabelText("Follow in")).toBeNull();
  fireEvent.click(dialog.getByRole("button", { name: /All issues/ }));
  fireEvent.click(dialog.getByRole("button", { name: "Approve" }));
  await waitFor(() => expect(approve).toHaveBeenCalledWith("cv:2", {
    request_ids: [7], monitor_mode: "all", volumes: [], quality_profile_id: null,
    language: "en", series_unit: "automatic", library_root: null,
  }));
  expect(preview).not.toHaveBeenCalled();
});

it("counts the books of a collected edition that was asked for", async () => {
  const group = (id: string, extra: object) => ({
    title_id: id, external_id: id, title: `Title ${id}`, cover_url: null, authors: [], work_type: "Comic", year: 2015, volume_count: null,
    library_manga_id: null, monitor_mode: "all", volumes: [], requests: [{ ...asked({ id: Number(id.slice(3)), title_id: id }), username: "reader" }], ...extra,
  }) as unknown as RequestGroup;
  vi.spyOn(api, "requestQueue").mockResolvedValue({
    open: [group("cv:8", { volume_count: 3 }), group("cv:9", { chapter_count: 9 }), group("mb:1", { volume_count: 7 })], answered: [],
  });
  mount(<RequestsPage />, null);
  expect(await screen.findByText(/3 books/)).toBeTruthy();
  expect(screen.getByText(/9 issues/)).toBeTruthy();
  expect(screen.queryByText(/7 books/)).toBeNull();

  vi.spyOn(api, "qualityProfiles").mockResolvedValue([]);
  fireEvent.click(screen.getByRole("button", { name: "Approve Title cv:8" }));
  const dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByRole("button", { name: /All books/ })).toBeTruthy();
  expect(dialog.queryByRole("button", { name: /All issues/ })).toBeNull();
});
