import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import QualityProfiles, { parseTerms } from "./QualityProfiles";

const notify = vi.fn();
vi.mock("../components", async (original) => ({
  ...(await original<typeof import("../components")>()),
  useApp: () => ({ notify }),
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("saves the allowed sources in their order, with tiers and terms", async () => {
  vi.spyOn(api, "qualityProfiles").mockResolvedValue([
    { id: 4, name: "Books", series_count: 2, sources: [{ kind: "usenet", temporary: false }, { kind: "torrent", temporary: true }], terms: [], upgrades: false, cutoff: 0 },
  ]);
  const save = vi.spyOn(api, "saveQualityProfile").mockResolvedValue({ id: 4 });
  render(<QualityProfiles />);
  fireEvent.click(await screen.findByRole("button", { name: "Edit Books" }));
  expect((screen.getByLabelText("Official platforms") as HTMLSelectElement).value).toBe("off");
  fireEvent.change(screen.getByLabelText("Torrents"), { target: { value: "permanent" } });
  fireEvent.click(screen.getByRole("button", { name: "Move Torrents up" }));
  fireEvent.change(screen.getByLabelText("Scored terms"), { target: { value: "digital = 10\n\nlow quality = -20" } });
  expect(screen.queryByLabelText("Cutoff score")).toBeNull();
  fireEvent.click(screen.getByLabelText("Replace files with better releases"));
  fireEvent.change(screen.getByLabelText("Cutoff score"), { target: { value: "10" } });
  fireEvent.click(screen.getByRole("button", { name: "Save profile" }));
  await waitFor(() => expect(save).toHaveBeenCalledWith({
    name: "Books",
    sources: [{ kind: "torrent", temporary: false }, { kind: "usenet", temporary: false }],
    terms: [{ term: "digital", score: 10 }, { term: "low quality", score: -20 }],
    upgrades: true,
    cutoff: 10,
  }, 4));
});

it("refuses a term without a score", () => {
  expect(parseTerms("digital")).toBeNull();
  expect(parseTerms("a = b = 5")).toEqual([{ term: "a = b", score: 5 }]);
});
