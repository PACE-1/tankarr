import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { request } from "../api";
import { ChapterReleaseSearchModal } from "./ChapterReleaseSearchModal";
import type { SlotUnit } from "../slotUnit";

const { notify } = vi.hoisted(() => ({ notify: vi.fn() }));
vi.mock("../components", async (load) => ({
  ...(await load<typeof import("../components")>()),
  useApp: () => ({ notify }),
}));
vi.mock("../api", async (load) => {
  const actual = await load<typeof import("../api")>();
  const mocked = vi.fn();
  return {
    ...actual,
    request: mocked,
    api: {
      ...actual.api,
      searchChapterReleases: () => mocked("search"),
      grabTorrent: (...args: unknown[]) => mocked("grab", args),
      slotHistory: async () => ({ events: [] }),
    },
  };
});

const release = (id: string, title: string, chapter: string | null, volume: string | null = null) => ({
  id, title, chapter, volume, provider: "prowlarr", provider_label: "Prowlarr", source_url: null,
  size: "60 MiB", seeders: 0, protocol: "usenet", match_score: 100, download: null,
  decision: { accepted: false, reasons: ["owned"] },
});

let answer: Record<string, unknown>;
beforeEach(() => {
  answer = {
    manga_id: "m", chapter: "2", volume: null, owned: true, replaceable: true,
    direct_releases: [], direct_sources: [],
    torrent: {
      provider: "aggregate", query: "Harbor 002", errors: [], providers: {}, discarded: {},
      results: [release("one", "Harbor 002 (2021)", "2"), release("pack", "Harbor 001-006 (2021)", "1-6")],
    },
  };
  vi.mocked(request).mockImplementation(async (path: string) =>
    path === "search" ? answer : { id: 1, status: "queued", title: "Harbor", message: "" });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const open = (unit: SlotUnit = "chapter") => render(
  <ChapterReleaseSearchModal
    manga={{ id: "m", title: "Harbor", preferred_language: "en", unit }}
    target={{ key: "2", chapter: "2", volume: null }}
    onClose={() => {}}
    onQueued={async () => {}}
  />,
);
const grabs = () => vi.mocked(request).mock.calls.filter(([path]) => path === "grab");

it("replaces an owned file only after a confirmation, and says which slot", async () => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Replace file" }));
  expect(confirm).toHaveBeenCalledOnce();
  expect(grabs()).toEqual([]);

  confirm.mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: "Replace file" }));
  await waitFor(() => expect(grabs()).toEqual([["grab", ["m", "prowlarr", "one", { chapter: "2", volume: null }, true]]]));
});

it("grabs a pack without touching the owned file", async () => {
  vi.spyOn(window, "confirm").mockReturnValue(true);
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Grab" }));
  await waitFor(() => expect(grabs()).toEqual([["grab", ["m", "prowlarr", "pack", undefined, true]]]));
});

it("does not offer what the import would refuse", async () => {
  answer.replaceable = false;
  open();
  const button = await screen.findByRole("button", { name: "Replace file" }) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  expect(button.title).toContain("Delete the file first");
});

it("speaks of issues for a comic, and of seeds only for a torrent", async () => {
  const torrent = answer.torrent as { results: Record<string, unknown>[] };
  torrent.results[0].decision = { accepted: true, reasons: ["matches issue 2"] };
  torrent.results[1] = { ...torrent.results[1], protocol: "torrent", seeders: 3 };
  open("issue");
  expect((await screen.findAllByText("Issue match")).length).toBeGreaterThan(0);
  expect(screen.getByText("Exact issue")).toBeTruthy();
  expect(screen.getByText("60 MiB · Usenet")).toBeTruthy();
  expect(screen.getByText("60 MiB · 3 seeds")).toBeTruthy();
  expect(screen.queryByText(/0 seeds/)).toBeNull();
});

it("puts the right release before a spin-off with the same number, and names both the release and the reason", async () => {
  const torrent = answer.torrent as { results: Record<string, unknown>[] };
  const spinOff = {
    ...release("spin", "Harbor - Choosing Sides 002 (2021)", "2"),
    decision: { accepted: false, reasons: ["does not name one issue of this work"] },
  };
  const right = {
    ...release("right", "Harbor 002 (2021) (Digital)", "2"),
    match_score: 90,
    decision: { accepted: true, reasons: ["matches issue 2"] },
  };
  torrent.results = [spinOff, right];
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  open("issue");
  const buttons = await screen.findAllByRole("button", { name: "Replace file" });
  const rows = buttons.map((button) => button.closest("article")!);
  expect(rows.map((row) => row.textContent)).toEqual([
    expect.stringContaining("Harbor 002 (2021) (Digital)"),
    expect.stringContaining("Choosing Sides"),
  ]);
  expect(rows[0].querySelector(".pill-success")?.textContent).toBe("Issue match");
  expect(rows[1].querySelector(".pill-success")).toBeNull();
  expect(rows[1].textContent).not.toContain("100%");

  fireEvent.click(buttons[0]);
  expect(confirm.mock.lastCall?.[0]).toContain("“Harbor 002 (2021) (Digital)”");
  expect(confirm.mock.lastCall?.[0]).not.toContain("rejected");
  fireEvent.click(buttons[1]);
  expect(confirm.mock.lastCall?.[0]).toContain("“Harbor - Choosing Sides 002 (2021)”");
  expect(confirm.mock.lastCall?.[0]).toContain("does not name one issue of this work");
  expect(grabs()).toEqual([]);
});

it.each([
  ["another number", "3", true],
  ["the searched number, which is still missing", "2", false],
])("asks before it grabs a rejected release with %s (#342)", async (_case, chapter, owned) => {
  answer.owned = owned;
  const torrent = answer.torrent as { results: Record<string, unknown>[] };
  torrent.results = [{
    ...release("spin", "Venom - Space Knight 003", chapter),
    decision: { accepted: false, reasons: ["does not name one issue of this work"] },
  }];
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  open("issue");
  fireEvent.click(await screen.findByRole("button", { name: "Grab" }));
  expect(confirm).toHaveBeenCalledOnce();
  expect(confirm.mock.lastCall?.[0]).toContain("“Venom - Space Knight 003”");
  expect(confirm.mock.lastCall?.[0]).toContain("does not name one issue of this work");
  expect(grabs()).toEqual([]);

  confirm.mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: "Grab" }));
  await waitFor(() => expect(grabs()[0]?.[1]).toHaveLength(5));
  expect((grabs()[0][1] as unknown[])[4]).toBe(true);
});

it.each([false, true])("asks before it takes a refused source release (owned: %s)", async (owned) => {
  const direct = (id: string, more: object) => ({
    id, manga_id: "m", chapter: "2", volume: null, provider: "mangadex", source_name: "Fixture Source",
    downloaded: false, version: 1, pages: 20, ...more,
  });
  answer.direct_releases = [
    direct("bad", { selection: { selected: false, rejected: true, reasons: ["Broken archive"] } }),
    ...(owned ? [direct("own", { downloaded: true })] : []),
  ];
  (answer.torrent as { results: unknown[] }).results = [];
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  open();
  fireEvent.click(await screen.findByRole("button", { name: owned ? "Replace file" : "Grab" }));
  expect(confirm).toHaveBeenCalledOnce();
  expect(confirm.mock.lastCall?.[0]).toContain("Fixture Source");
  expect(confirm.mock.lastCall?.[0]).toContain("Broken archive");
});

it("grabs an accepted release at once", async () => {
  answer.owned = false;
  const torrent = answer.torrent as { results: Record<string, unknown>[] };
  torrent.results = [{ ...release("one", "Harbor 002 (2021)", "2"), decision: { accepted: true, reasons: ["matches"] } }];
  const confirm = vi.spyOn(window, "confirm");
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Grab" }));
  await waitFor(() => expect(grabs()).toEqual([["grab", ["m", "prowlarr", "one", { chapter: "2", volume: null }, false]]]));
  expect(confirm).not.toHaveBeenCalled();
});
