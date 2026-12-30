import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { chapterLabel } from "./components";
import { FileDeleteModal } from "./pages/SeriesPage";
import { automaticSearchNotice, countNoun, countUnit, libraryStatus, publicationStatus } from "./seriesStatus";
import { jobSlotUnit, seriesSlotUnit, slotUnit, tu, WORDING } from "./slotUnit";
import type { Chapter, Manga } from "./types";

afterEach(cleanup);

const series = (metadata: Record<string, unknown>, extra: Partial<Manga> = {}) => ({
  id: "m", title: "Batman", chapter_count: 13, downloaded_count: 11, monitor_mode: "none", metadata, ...extra,
}) as unknown as Manga;
const manga = series({ content_kind: "manga" });
const comic = series({ content_kind: "comic" });
const collected = series({ content_kind: "comic", collected: true });

it("says issue or book in every text a comic page shows, with the same values", () => {
  const values = (text: string) => [...text.matchAll(/\{(\w+)\}/g)].map((match) => match[1]).sort();
  for (const [text, variants] of Object.entries(WORDING)) {
    expect(text).toMatch(/chapter|\bCh\b/i);
    for (const variant of [variants.issue, variants.book]) {
      expect(variant.replaceAll("{chapter}", "")).not.toMatch(/chapter/i);
      expect(values(variant)).toEqual(values(text));
    }
    expect(variants.book).not.toMatch(/issue/i);
  }
  expect(tu("chapter", "All chapters")).toBe("All chapters");
  expect(tu("issue", "All chapters")).toBe("All issues");
  expect(tu("book", "All chapters")).toBe("All books");
});

it("tells chapters, issues and the books of a collected run apart", () => {
  expect([manga, comic, collected].map(seriesSlotUnit)).toEqual(["chapter", "issue", "book"]);
  expect(seriesSlotUnit(series({}, { category: "comic" }))).toBe("issue");
  // Only a comic run can be a line of collected books.
  expect(slotUnit(false, true)).toBe("chapter");
  expect(jobSlotUnit({ manga_is_comic: true, manga_is_collected: true })).toBe("book");
  expect(chapterLabel(null, "2")).toBe("Chapter 2");
  expect(chapterLabel(null, "2", "issue")).toBe("Issue #2");
  expect(chapterLabel(null, "Annual 1", "issue")).toBe("Annual #1");
  expect(chapterLabel(null, "2", "book")).toBe("Book 2");
  expect(chapterLabel("3", null, "issue")).toBe("Volume 3");
});

it("counts and describes a comic without chapters", () => {
  expect(countNoun(countUnit(manga), 13)).toBe("chapters");
  for (const [item, noun] of [[comic, "issues"], [collected, "books"]] as const) {
    expect(countNoun(countUnit(item), 13)).toBe(noun);
    const said = [
      libraryStatus(item).title,
      publicationStatus(item).title,
      publicationStatus({ ...item, status: "completed" }).title,
      publicationStatus({ ...item, status: "ongoing" }).title,
      publicationStatus({ ...item, status: "hiatus" }).title,
      automaticSearchNotice(item),
      automaticSearchNotice({ ...item, monitor_mode: "on_completion" }),
    ].join(" ");
    expect(said).toContain(noun);
    expect(said).not.toMatch(/chapter/i);
  }
});

it.each([["issue", "issue #4"], ["book", "book 4"]] as const)("names the file of one %s that is deleted", (unit, name) => {
  const chapter = { id: "c", chapter: "4", volume: null, language: "en", library_path: null } as unknown as Chapter;
  render(<FileDeleteModal target={{ kind: "chapter", chapter }} unit={unit} busy={false} onClose={vi.fn()} onConfirm={vi.fn()} />);
  expect(screen.getByRole("dialog").textContent).toContain(`Delete the file of ${name}`);
  expect(screen.getByRole("dialog").textContent).not.toMatch(/chapter/i);
});
