import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import payloads from "./apiPayloads.json";
import AuthGate from "./AuthGate";

const series = payloads.requesterLibrary[0];
const replies: Record<string, unknown> = {
  "/api/auth/status": { ...payloads.authStatus, username: "reader", role: "requester" },
  "/api/requests/options": { languages: ["en"], default_language: "en", discovery_enabled: false, quota: null },
  "/api/manga": payloads.requesterLibrary,
  [`/api/manga/${series.id}`]: series,
  [`/api/manga/${series.id}/reader-link`]: {
    reader: "tankarr",
    available: true,
    books: [{ chapter_id: "example-book", book_id: "example-book", label: "Volume 1", url: "#/reader/example-book" }],
    bookmark: { chapter_id: "example-book", page_index: 4, label: "Volume 1", url: "#/reader/example-book?page=5" },
  },
};

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); window.location.hash = ""; });

it("shows a requester the library and the books, and asks for nothing an administrator needs", async () => {
  const asked: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://localhost").pathname;
    asked.push(path);
    return new Response(JSON.stringify(replies[path] ?? { detail: "Not allowed" }), {
      status: path in replies ? 200 : 403,
      headers: { "Content-Type": "application/json" },
    });
  }));
  window.location.hash = "#/settings";
  render(<AuthGate />);

  // The address of an administrator's page shows the library instead.
  expect((await screen.findAllByText(series.title)).length).toBeGreaterThan(0);
  expect(screen.queryByText("Settings")).toBeNull();
  expect(screen.queryByText("Add New")).toBeNull();
  expect(screen.queryByText("Refresh All")).toBeNull();

  act(() => { window.location.hash = `#/series/${series.id}`; });
  expect((await screen.findByRole("link", { name: "Volume 1" })).getAttribute("href")).toBe("#/reader/example-book");
  expect(screen.getByRole("link", { name: "Continue from bookmark" }).getAttribute("href")).toBe("#/reader/example-book?page=5");
  expect(asked.filter((path) => !(path in replies))).toEqual([]);
});
