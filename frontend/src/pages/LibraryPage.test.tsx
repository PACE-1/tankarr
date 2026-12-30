import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { AppActionsContext } from "../components";
import type { Manga } from "../types";
import LibraryPage from "./LibraryPage";

const series = (id: string, title: string, language: string, category?: string) =>
  ({
    id,
    title,
    provider: "catalogue",
    source_name: null,
    cover_url: null,
    preferred_language: language,
    monitor_mode: "all",
    authors: [],
    created_at: "2026-01-01T00:00:00Z",
    chapters: [],
    metadata: null,
    status: "unknown",
    downloaded_count: 0,
    missing_count: 0,
    category,
  }) as unknown as Manga;

const rows = [
  series("a", "Alpha story", "en", "manga"),
  series("b", "Beta story", "it", "comic"),
  series("c", "Gamma story", "en", "manga"),
];

vi.mock("../useLibrary", () => ({
  useLibrary: () => ({ data: rows, loading: false, error: null, refresh: vi.fn().mockResolvedValue(undefined) }),
}));

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
});
afterEach(cleanup);

const titles = () => Array.from(document.querySelectorAll(".poster-title")).map((node) => node.textContent);

const renderPage = () =>
  render(
    <AppActionsContext.Provider value={{ notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
      <LibraryPage />
    </AppActionsContext.Provider>,
  );

it("filters the library by language and combines with the text filter", () => {
  renderPage();
  expect(screen.getByRole("textbox", { name: "Filter library" })).toBeTruthy();
  expect(screen.getByRole("combobox", { name: "Sort library" })).toBeTruthy();
  const language = screen.getByRole("combobox", { name: "Filter library by language" });
  expect(titles()).toEqual(["Alpha story", "Beta story", "Gamma story"]);
  expect(screen.getByRole("option", { name: "English (2)" })).toBeTruthy();
  expect(screen.getByRole("option", { name: "Italiano (1)" })).toBeTruthy();

  fireEvent.change(language, { target: { value: "en" } });
  expect(titles()).toEqual(["Alpha story", "Gamma story"]);

  fireEvent.change(screen.getByPlaceholderText("Filter library…"), { target: { value: "gamma" } });
  expect(titles()).toEqual(["Gamma story"]);

  fireEvent.change(language, { target: { value: "it" } });
  expect(titles()).toEqual([]);
  expect(screen.getByText("No series match the filter")).toBeTruthy();

  fireEvent.change(language, { target: { value: "" } });
  expect(titles()).toEqual(["Gamma story"]);
});

it("remembers the chosen language between visits", () => {
  window.localStorage.setItem("tankarr.library.language.v1", "it");
  renderPage();
  expect(titles()).toEqual(["Beta story"]);
  expect((screen.getByRole("combobox", { name: "Filter library by language" }) as HTMLSelectElement).value).toBe("it");
});

it("filters the library by category and labels each cover", () => {
  renderPage();
  const category = screen.getByRole("combobox", { name: "Filter library by category" });
  expect(Array.from((category as HTMLSelectElement).options).map((option) => option.textContent)).toEqual([
    "All categories",
    "Manga (2)",
    "Comic (1)",
  ]);
  expect(Array.from(document.querySelectorAll(".poster-category")).map((node) => node.textContent)).toEqual([
    "Manga",
    "Comic",
    "Manga",
  ]);

  fireEvent.change(category, { target: { value: "comic" } });
  expect(titles()).toEqual(["Beta story"]);
  expect(window.localStorage.getItem("tankarr.library.category.v1")).toBe("comic");

  fireEvent.change(screen.getByRole("combobox", { name: "Filter library by language" }), { target: { value: "en" } });
  expect(titles()).toEqual([]);

  fireEvent.change(category, { target: { value: "" } });
  expect(titles()).toEqual(["Alpha story", "Gamma story"]);
  expect(window.localStorage.getItem("tankarr.library.category.v1")).toBeNull();
});

it("remembers the chosen category and drops one the library no longer has", () => {
  window.localStorage.setItem("tankarr.library.category.v1", "manga");
  renderPage();
  expect(titles()).toEqual(["Alpha story", "Gamma story"]);
  cleanup();

  window.localStorage.setItem("tankarr.library.category.v1", "manhwa");
  renderPage();
  expect(titles()).toEqual(["Alpha story", "Beta story", "Gamma story"]);
  expect((screen.getByRole("combobox", { name: "Filter library by category" }) as HTMLSelectElement).value).toBe("");
  expect(window.localStorage.getItem("tankarr.library.category.v1")).toBeNull();
});

it("sorts recent arrivals first, keeps unknown dates last and remembers the direction", () => {
  rows[0].last_library_update = "2026-03-02T10:00:00Z";
  rows[2].last_library_update = "2026-03-03T10:00:00Z";
  try {
    const { unmount } = renderPage();
    const select = screen.getByRole("option", { name: "Sort: Last updated" }).closest("select")!;
    fireEvent.change(select, { target: { value: "updated" } });
    expect(titles()).toEqual(["Gamma story", "Alpha story", "Beta story"]);
    expect(screen.getByText("Date unavailable")).toBeTruthy();
    expect(document.querySelector("time")?.dateTime).toBe(rows[2].last_library_update);
    fireEvent.click(screen.getByRole("button", { name: "Sort ascending" }));
    expect(titles()).toEqual(["Alpha story", "Gamma story", "Beta story"]);
    unmount();
    renderPage();
    expect(titles()).toEqual(["Alpha story", "Gamma story", "Beta story"]);
  } finally {
    delete rows[0].last_library_update;
    delete rows[2].last_library_update;
  }
});

it("returns to the same page, filter text and scroll place in one session", () => {
  const extra = Array.from({ length: 65 }, (_, index) => series(`x${index}`, `Long run ${String(index).padStart(2, "0")}`, "en", "manga"));
  rows.push(...extra);
  const inContent = () => render(
    <div className="content">
      <AppActionsContext.Provider value={{ notify: vi.fn(), refreshJobs: vi.fn(), refreshHealth: vi.fn() }}>
        <LibraryPage />
      </AppActionsContext.Provider>
    </div>,
  );
  try {
    const { unmount } = inContent();
    const filter = () => screen.getByPlaceholderText("Filter library…") as HTMLInputElement;
    fireEvent.change(filter(), { target: { value: "long" } });
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(titles()[0]).toBe("Long run 30");
    const content = document.querySelector(".content")!;
    content.scrollTop = 420;
    fireEvent.scroll(content);
    unmount();

    inContent();
    expect(filter().value).toBe("long");
    expect(titles()[0]).toBe("Long run 30");
    expect(document.querySelector(".content")!.scrollTop).toBe(420);

    // A new filter still starts at the first page.
    fireEvent.change(filter(), { target: { value: "long run" } });
    expect(titles()[0]).toBe("Long run 00");
  } finally {
    rows.splice(3);
  }
});

it("counts the filters in use on the Filters button", () => {
  renderPage();
  const toggle = screen.getByRole("button", { name: "Filters" });
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  fireEvent.change(screen.getByRole("combobox", { name: "Filter library by language" }), { target: { value: "en" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Filter library by category" }), { target: { value: "manga" } });
  expect(toggle.textContent).toContain("Filters (2)");
});

it("offers one check for new releases instead of two refresh buttons", () => {
  const run = vi.spyOn(api, "runMonitor").mockResolvedValue({ checked: 3, queued: 0 });
  renderPage();
  expect(screen.queryByRole("button", { name: /refresh/i })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Check for new releases" }));
  expect(run).toHaveBeenCalledOnce();
});
