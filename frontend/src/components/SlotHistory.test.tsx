import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { SlotHistory } from "./SlotHistory";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("lists what happened to the item, with the reason and how often", async () => {
  const read = vi.spyOn(api, "slotHistory").mockResolvedValue({
    events: [
      { id: 2, event: "failed", release_title: "River Birds v03", source: "Indexer", detail: "No peers", times: 1, at: "2026-01-02T00:00:00Z" },
      { id: 1, event: "rejected", release_title: "River Birds v03 (dead)", source: "Indexer", detail: "no seeders", times: 4, at: "2026-01-01T00:00:00Z" },
    ],
  });
  render(<SlotHistory mangaId="m" chapter={null} volume="3" />);
  const [failed, rejected] = await screen.findAllByRole("listitem");
  expect(failed.textContent).toContain("Failed River Birds v03 · Indexer · No peers");
  expect(rejected.textContent).toContain("no seeders · seen 4 times");
  expect(read.mock.calls[0].slice(0, 3)).toEqual(["m", null, "3"]);
});

it("says so when nothing happened yet", async () => {
  vi.spyOn(api, "slotHistory").mockResolvedValue({ events: [] });
  render(<SlotHistory mangaId="m" chapter="4" volume={null} />);
  expect(await screen.findByText("Nothing has happened to this item yet.")).toBeTruthy();
});
