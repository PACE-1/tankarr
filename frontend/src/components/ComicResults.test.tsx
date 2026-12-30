import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api, request } from "../api";
import { ComicResults, type ComicRun } from "./ComicResults";
import { RequestOptionsContext } from "./RequestDialog";
import type { TitleRequest } from "../types";

const { navigate, notify } = vi.hoisted(() => ({ navigate: vi.fn(), notify: vi.fn() }));
vi.mock("../components", async (load) => ({
  ...(await load<typeof import("../components")>()),
  navigate,
  useAppActions: () => ({ notify }),
}));
vi.mock("../api", async (load) => ({ ...(await load<typeof import("../api")>()), request: vi.fn() }));

const run = (id: string, title: string, extra: Partial<ComicRun> = {}): ComicRun => ({
  id, title, year: 2021, publisher: "Marvel", issue_count: 5, description: "", cover_url: null,
  numbered_from_one: true, library_manga_id: null, shares_title: false, content_rating: null, ...extra,
});

let runs: ComicRun[];
let finishAdding: () => void;
let posted: Record<string, unknown> | undefined;
let paths: string[];

beforeEach(() => {
  posted = undefined;
  paths = [];
  vi.mocked(request).mockImplementation(async (path: string, options?: RequestInit) => {
    paths.push(path);
    if (path.startsWith("/api/search/comics")) return { results: runs };
    if (path === "/api/manga/manual") {
      posted = JSON.parse(String(options?.body));
      await new Promise<void>((resolve) => { finishAdding = resolve; });
      return { id: "added", title: "Added" };
    }
    return {};
  });
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

it("opens the added comic while its search is still shown", async () => {
  runs = [run("1", "First Run")];
  render(<ComicResults query="first" language="en" showAdult={false} />);
  fireEvent.click(await screen.findByRole("button", { name: "Add" }));
  await waitFor(() => expect(posted).toBeTruthy());
  finishAdding();
  await waitFor(() => expect(navigate).toHaveBeenCalledWith("/series/added"));
  expect(posted?.monitor_mode).toBe("all");
});

it("stays where the user went when an addition ends late", async () => {
  runs = [run("1", "First Run")];
  const view = render(<ComicResults query="first" language="en" showAdult={false} />);
  fireEvent.click(await screen.findByRole("button", { name: "Add" }));
  await waitFor(() => expect(posted).toBeTruthy());
  view.rerender(<ComicResults query="second" language="en" showAdult={false} />);
  finishAdding();
  // The addition itself is completed: the pin and the search still happen.
  await waitFor(() => expect(paths).toContain("/api/manga/added/search"));
  expect(notify).toHaveBeenCalledWith("success", "Added added.");
  expect(navigate).not.toHaveBeenCalled();
  expect((await screen.findByRole("button", { name: "Add" }) as HTMLButtonElement).disabled).toBe(false);
});

it("does not come back after the page was left", async () => {
  runs = [run("1", "First Run")];
  const view = render(<ComicResults query="first" language="en" showAdult={false} />);
  fireEvent.click(await screen.findByRole("button", { name: "Add" }));
  await waitFor(() => expect(posted).toBeTruthy());
  view.unmount();
  finishAdding();
  await waitFor(() => expect(paths).toContain("/api/manga/added/search"));
  expect(navigate).not.toHaveBeenCalled();
});

it("explains a run that the catalogue dates a year later than the search", async () => {
  runs = [run("1", "Venom (2017)", { year: 2017, asked_year: 2016 }), run("2", "Venom (2018)", { year: 2018, asked_year: null })];
  render(<ComicResults query="Venom 2016" language="en" showAdult={false} />);
  expect(await screen.findAllByText(/^Comic Vine dates this run/)).toHaveLength(1);
  expect(screen.getByText(/^Comic Vine dates this run 2017, not 2016\./)).toBeTruthy();
});

it("hides comics marked as adult, says how many and what it cannot know", async () => {
  runs = [run("1", "Everyday Run"), run("2", "Explicit Run", { content_rating: "erotica" })];
  const view = render(<ComicResults query="run" language="en" showAdult={false} />);
  await screen.findByRole("heading", { name: "Everyday Run" });
  expect(screen.queryByRole("heading", { name: "Explicit Run" })).toBeNull();
  expect(screen.getByText("1 adult comic is hidden.")).toBeTruthy();
  expect(screen.getByText(/Comic Vine has no age ratings/)).toBeTruthy();
  view.rerender(<ComicResults query="run" language="en" showAdult />);
  expect(screen.getByRole("heading", { name: "Explicit Run" })).toBeTruthy();
});

it("downloads nothing for a run that shares name and year with one in the library", async () => {
  runs = [run("2", "King in Black (1 issue) (2021)", { shares_title: true, issue_count: 1 })];
  render(<ComicResults query="king" language="en" showAdult={false} />);
  fireEvent.click(await screen.findByRole("button", { name: "Add" }));
  await waitFor(() => expect(posted).toBeTruthy());
  finishAdding();
  await waitFor(() => expect(navigate).toHaveBeenCalled());
  expect(posted?.monitor_mode).toBe("none");
  expect(paths).not.toContain("/api/manga/added/search");
});

it("tells the books that collect a run from the run itself", async () => {
  runs = [
    run("1", "Absolute Batman", { issue_count: 20 }),
    run("2", "Absolute Batman", { issue_count: 3, collected: true }),
  ];
  render(<ComicResults query="absolute batman" language="en" showAdult={false} />);
  expect(await screen.findByText("Marvel · 20 issues")).toBeTruthy();
  expect(screen.getByText("Collected edition")).toBeTruthy();
  expect(screen.getByText("Marvel · 3 books")).toBeTruthy();
});

it.each([
  { listed: ["0", "1", "2"], mode: "all" },
  { listed: undefined, mode: null },
])("follows a run with an issue #0 once its issues are known ($listed)", async ({ listed, mode }) => {
  runs = [run("1", "Civil War II", { numbered_from_one: false })];
  const answer = vi.mocked(request).getMockImplementation()!;
  let changed: string | null = null;
  vi.mocked(request).mockImplementation(async (path: string, options?: RequestInit) => {
    if (path === "/api/manga/added" && options?.method === "PATCH") changed = JSON.parse(String(options.body)).monitor_mode;
    if (path === "/api/manga/added") return { id: "added", metadata: { issue_numbers: listed } };
    return answer(path, options);
  });
  vi.spyOn(api, "updateManga").mockImplementation(async (_id, changes) => { changed = changes.monitor_mode ?? null; return {} as never; });
  render(<ComicResults query="civil war" language="en" showAdult={false} />);
  fireEvent.click(await screen.findByRole("button", { name: "Add" }));
  await waitFor(() => expect(posted).toBeTruthy());
  expect(posted?.monitor_mode).toBe("none");
  finishAdding();
  await waitFor(() => expect(navigate).toHaveBeenCalled());
  expect(changed).toBe(mode);
  expect(paths.includes("/api/manga/added/search")).toBe(mode === "all");
  expect(notify.mock.calls.some(([kind]) => kind === "error")).toBe(mode === null);
});

const options = { languages: ["en"], default_language: "en", discovery_enabled: false, comics: true, quota: null };
const asRequester = (query = "first") => (
  <RequestOptionsContext.Provider value={options}>
    <ComicResults query={query} language="en" showAdult={false} />
  </RequestOptionsContext.Provider>
);

it("lets a requester ask for a run, and never adds it", async () => {
  runs = [
    run("1", "First Run", { title_id: "cv:1", cover_url: "https://comics.example/1.jpg", description: "Worlds collide." }),
    run("2", "Second Run", { title_id: "cv:2", title_state: "pending" }),
  ];
  const create = vi.spyOn(api, "createRequest").mockResolvedValue({ state: "pending" } as TitleRequest);
  vi.spyOn(api, "requestOptions").mockResolvedValue(options);
  render(asRequester());
  expect(await screen.findByText("Worlds collide.")).toBeTruthy();
  expect(document.querySelector("img")?.getAttribute("src")).toBe("https://comics.example/1.jpg");
  expect(screen.queryByRole("button", { name: "Add" })).toBeNull();
  // One is requested already.
  expect(screen.queryByRole("button", { name: "Request Second Run" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Request First Run" }));
  // A comic is asked for as a whole.
  expect(screen.queryByRole("button", { name: /Single volumes/ })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Send request" }));
  await waitFor(() => expect(screen.getAllByText("Requested")).toHaveLength(2));
  expect(create).toHaveBeenCalledWith({ title_id: "cv:1", scope: "all", volumes: [], language: "en", note: "" });
  expect(paths.every((path) => path.startsWith("/api/search/comics?q=first"))).toBe(true);
});

it("asks the server for adult runs only when the requester wants them", async () => {
  vi.mocked(request).mockImplementation(async (path: string) => {
    paths.push(path);
    return path.includes("adult=true")
      ? { results: [run("6", "Night Run", { title_id: "cv:6", content_rating: "erotica" })], hidden_adult: 0 }
      : { results: [], hidden_adult: 1 };
  });
  const create = vi.spyOn(api, "createRequest").mockResolvedValue({ state: "pending" } as TitleRequest);
  vi.spyOn(api, "requestOptions").mockResolvedValue(options);
  render(asRequester());
  expect(await screen.findByText("1 adult comic is hidden.")).toBeTruthy();
  expect(screen.queryByText("Night Run")).toBeNull();
  fireEvent.click(screen.getByRole("checkbox", { name: "Show adult comics" }));
  fireEvent.click(await screen.findByRole("button", { name: "Request Night Run" }));
  fireEvent.click(screen.getByRole("button", { name: "Send request" }));
  await waitFor(() => expect(create).toHaveBeenCalledWith(expect.objectContaining({ title_id: "cv:6", adult: true })));
  expect(paths).toEqual(["/api/search/comics?q=first", "/api/search/comics?q=first&adult=true"]);
});

it("asks for the books of a collected edition, not for issues", async () => {
  runs = [run("8", "First Library", { title_id: "cv:8", collected: true })];
  vi.spyOn(api, "requestOptions").mockResolvedValue(options);
  render(asRequester());
  fireEvent.click(await screen.findByRole("button", { name: "Request First Library" }));
  expect(screen.getByText("You ask for every book of this edition.")).toBeTruthy();
  expect(screen.queryByText(/every issue/)).toBeNull();
});

it("says that comics are only served in English and can add the run in English", async () => {
  runs = [run("1", "First Run", { original_language: "en" })];
  render(<ComicResults query="first" language="it" showAdult={false} />);
  expect(await screen.findByText(/only searched in English\. In Italian/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Reading language"), { target: { value: "en" } });
  expect(screen.queryByText(/only searched in English/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  await waitFor(() => expect(posted).toBeTruthy());
  finishAdding();
  expect(posted).toMatchObject({ language: "en", original_language: "en" });
});

it("claims no original language for a publisher it does not know", async () => {
  runs = [run("1", "Erste Reihe", { publisher: "Panini", original_language: null })];
  render(<ComicResults query="erste" language="en" showAdult={false} />);
  expect(await screen.findByRole("button", { name: "Add" })).toBeTruthy();
  expect(screen.queryByLabelText("Reading language")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  await waitFor(() => expect(posted).toBeTruthy());
  finishAdding();
  expect(posted?.original_language).toBeNull();
});

it("warns a requester who asks for a comic in another language", async () => {
  runs = [run("1", "First Run", { title_id: "cv:1" })];
  vi.spyOn(api, "requestOptions").mockResolvedValue(options);
  render(
    <RequestOptionsContext.Provider value={{ ...options, languages: ["en", "it"], default_language: "it" }}>
      <ComicResults query="first" language="it" showAdult={false} />
    </RequestOptionsContext.Provider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Request First Run" }));
  expect(screen.getByText(/only searched in English/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Reading language"), { target: { value: "en" } });
  expect(screen.queryByText(/only searched in English/)).toBeNull();
});
