import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { anilistApi } from "../anilistApi";
import type { AniListStatus } from "../types";
import { AniListProgress } from "./AniListProgress";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const off: AniListStatus = { available: true, authorize_url: "https://anilist.co/api/v2/oauth/authorize?client_id=1", connected: false };
const connected: AniListStatus = { ...off, connected: true, name: "Reader", enabled: false, stopped: false, last_sent_at: null, waiting: 0, failed: 0 };

it("stays hidden until an administrator has set it up", async () => {
  const status = vi.spyOn(anilistApi, "anilistProgress").mockResolvedValue({ ...off, available: false });
  const { container } = render(<AniListProgress />);
  await waitFor(() => expect(status).toHaveBeenCalled());
  expect(container.innerHTML).toBe("");
});

it("connects, shows what would change, and only then offers to start", async () => {
  vi.spyOn(anilistApi, "anilistProgress").mockResolvedValue(off);
  const connect = vi.spyOn(anilistApi, "connectAniList").mockResolvedValue(connected);
  vi.spyOn(anilistApi, "previewAniList").mockResolvedValue({
    changes: [{ manga_id: "a", title: "Example", unit: "chapters", before: 3, after: 12 }],
    unchanged: [{ manga_id: "b", title: "Other", reason: "not_listed" }],
  });
  const start = vi.spyOn(anilistApi, "switchAniList").mockResolvedValue({ ...connected, enabled: true });
  render(<AniListProgress />);
  const code = await screen.findByLabelText("Paste the code here") as HTMLInputElement;
  fireEvent.change(code, { target: { value: " fixture-code " } });
  fireEvent.click(screen.getByRole("button", { name: "Connect" }));
  await screen.findByText("Connected as Reader");
  expect(connect).toHaveBeenCalledWith("fixture-code");
  expect(screen.queryByRole("button", { name: "Start sending" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Show what would change" }));
  await screen.findByText("chapter 3 → 12");
  expect(screen.getByText("Not on your AniList list")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Start sending" }));
  await screen.findByText("Nothing has been sent yet.");
  expect(start).toHaveBeenCalledWith(true);
});

it("says that the connection ended and asks to connect again", async () => {
  vi.spyOn(anilistApi, "anilistProgress").mockResolvedValue({ ...connected, enabled: true, stopped: true });
  render(<AniListProgress />);
  expect((await screen.findByRole("alert")).textContent).toMatch(/Connect again/);
  expect(screen.getByLabelText("Paste the code here")).toBeTruthy();
});
