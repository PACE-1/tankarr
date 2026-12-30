import type { Manga } from "./types";
import { msg, t } from "./i18n";

/** What the numbered items of a series are called. The "issues" of a comic
 * run that collects another one are books. */
export type SlotUnit = "chapter" | "issue" | "book";

export function slotUnit(comic?: boolean, collected?: boolean): SlotUnit {
  if (!comic) return "chapter";
  return collected ? "book" : "issue";
}

export function seriesSlotUnit(manga: Pick<Manga, "category" | "metadata">): SlotUnit {
  const comic = manga.category === "comic" || manga.metadata?.content_kind === "comic";
  return slotUnit(comic, manga.metadata?.collected);
}

export function jobSlotUnit(job: { manga_is_comic?: boolean; manga_is_collected?: boolean }): SlotUnit {
  return slotUnit(job.manga_is_comic, job.manga_is_collected);
}

type Wording = Record<Exclude<SlotUnit, "chapter">, string>;

/** Every text about chapters that a comic page shows, said of issues and of
 * books. A new one belongs here, not in a condition of its own. */
export const WORDING: Record<string, Wording> = {
  [msg("Chapter")]: { issue: msg("Issue"), book: msg("Book") },
  [msg("Chapters")]: { issue: msg("Issues"), book: msg("Books") },
  [msg("Ch #")]: { issue: msg("Issue #"), book: msg("Book #") },
  [msg("Chapter {number}")]: { issue: msg("Issue #{number}"), book: msg("Book {number}") },
  // Monitoring
  [msg("All chapters")]: { issue: msg("All issues"), book: msg("All books") },
  [msg("Future chapters")]: { issue: msg("Future issues"), book: msg("Future books") },
  [msg("Existing chapters")]: { issue: msg("Existing issues"), book: msg("Existing books") },
  [msg("Download every available chapter, then keep watching for new releases.")]: {
    issue: msg("Download every available issue, then keep watching for new releases."),
    book: msg("Download every available book, then keep watching for new releases."),
  },
  [msg("Use today's releases as a baseline and download only chapters published later.")]: {
    issue: msg("Use today's releases as a baseline and download only issues published later."),
    book: msg("Use today's releases as a baseline and download only books published later."),
  },
  [msg("Download the chapters available now without monitoring future releases.")]: {
    issue: msg("Download the issues available now without monitoring future releases."),
    book: msg("Download the books available now without monitoring future releases."),
  },
  [msg("Track the series and its chapter index without automatic downloads.")]: {
    issue: msg("Track the series and its list of issues without automatic downloads."),
    book: msg("Track the series and its list of books without automatic downloads."),
  },
  // Publication and library status
  [msg("No new chapters are expected from this work.")]: {
    issue: msg("No new issues are expected from this work."),
    book: msg("No new books are expected from this work."),
  },
  [msg("Publication is paused according to {reporters}. Monitoring continues and the work is rechecked on every refresh; no new chapters are expected until it resumes.")]: {
    issue: msg("Publication is paused according to {reporters}. Monitoring continues and the work is rechecked on every refresh; no new issues are expected until it resumes."),
    book: msg("Publication is paused according to {reporters}. Monitoring continues and the work is rechecked on every refresh; no new books are expected until it resumes."),
  },
  [msg("Future chapters may still be released.")]: {
    issue: msg("Future issues may still be released."),
    book: msg("Future books may still be released."),
  },
  [msg("Tankarr cannot yet determine whether future chapters are expected.")]: {
    issue: msg("Tankarr cannot yet determine whether future issues are expected."),
    book: msg("Tankarr cannot yet determine whether future books are expected."),
  },
  [msg("Indexed chapters present")]: { issue: msg("Indexed issues present"), book: msg("Indexed books present") },
  [msg("All {total} currently indexed {noun} are imported. The complete chapter count and numbering have not been verified.")]: {
    issue: msg("All {total} currently indexed {noun} are imported. The complete issue count and numbering have not been verified."),
    book: msg("All {total} currently indexed {noun} are imported. The complete book count and numbering have not been verified."),
  },
  [msg("Automatic searches are off for this series: its monitoring is Manual. Only books and chapters you monitor yourself are searched.")]: {
    issue: msg("Automatic searches are off for this series: its monitoring is Manual. Only issues you monitor yourself are searched."),
    book: msg("Automatic searches are off for this series: its monitoring is Manual. Only books you monitor yourself are searched."),
  },
  [msg("Automatic searches start when the work is completed: until then only books and chapters you monitor yourself are searched.")]: {
    issue: msg("Automatic searches start when the work is completed: until then only issues you monitor yourself are searched."),
    book: msg("Automatic searches start when the work is completed: until then only books you monitor yourself are searched."),
  },
  // The series page
  [msg("Progress against the distinct chapters available from the sources, including chapters already in your library.")]: {
    issue: msg("Progress against the distinct issues available from the sources, including issues already in your library."),
    book: msg("Progress against the distinct books available from the sources, including books already in your library."),
  },
  [msg("No official source is mapped, so the real chapter count is unknown; {count} are offered by the sources so far and Tankarr follows whoever publishes the newest chapter first.")]: {
    issue: msg("The catalogue gives no issue count, so the real one is unknown; {count} are offered by the sources so far."),
    book: msg("The catalogue gives no book count, so the real one is unknown; {count} are offered by the sources so far."),
  },
  [msg("Chapter count from the official source ({source})")]: {
    issue: msg("Issue count from the official source ({source})"),
    book: msg("Book count from the official source ({source})"),
  },
  [msg("Verified published chapters; new releases are still monitored. Source: {source}")]: {
    issue: msg("Verified published issues; new releases are still monitored. Source: {source}"),
    book: msg("Verified published books; new releases are still monitored. Source: {source}"),
  },
  [msg("Latest official chapter")]: { issue: msg("Latest official issue"), book: msg("Latest official book") },
  [msg("Latest available chapter")]: { issue: msg("Latest available issue"), book: msg("Latest available book") },
  [msg("{count} expected chapters are not exposed by the current download-provider index.")]: {
    issue: msg("{count} expected issues are not exposed by the current download-provider index."),
    book: msg("{count} expected books are not exposed by the current download-provider index."),
  },
  [msg("Re-check every download source for new releases and reload the catalogue metadata (cover, description, counts). New chapters of a monitored series are queued for download.")]: {
    issue: msg("Re-check every download source for new releases and reload the catalogue metadata (cover, description, counts). New issues of a monitored series are queued for download."),
    book: msg("Re-check every download source for new releases and reload the catalogue metadata (cover, description, counts). New books of a monitored series are queued for download."),
  },
  [msg("{reason}. Tankarr replaces it from another source when one carries the chapter; until then the file is kept.")]: {
    issue: msg("{reason}. Tankarr replaces it from another source when one carries the issue; until then the file is kept."),
    book: msg("{reason}. Tankarr replaces it from another source when one carries the book; until then the file is kept."),
  },
  [msg("chapters unknown")]: { issue: msg("issues unknown"), book: msg("books unknown") },
  [msg("Missing books and chapters can be translated into {language}. Machine translations retain their source and model in the archive metadata.")]: {
    issue: msg("Missing issues can be translated into {language}. Machine translations retain their source and model in the archive metadata."),
    book: msg("Missing books can be translated into {language}. Machine translations retain their source and model in the archive metadata."),
  },
  [msg("Automatic uses the original-work catalogue ({count} {noun}). Use a manual total when your managed edition combines or splits that work differently (a 12-book Viz run of an 18-tankobon work, an 8-book omnibus). It changes the expected slots, never the imported-file count, survives metadata refreshes, and when the series is tracked by chapters it also tells Tankarr which chapters each owned book covers.")]: {
    issue: msg("Automatic uses the catalogue ({count} {noun}). A manual total changes the expected issues, never the imported-file count, and survives metadata refreshes."),
    book: msg("Automatic uses the catalogue ({count} {noun}). A manual total changes the expected books, never the imported-file count, and survives metadata refreshes."),
  },
  [msg("single chapters")]: { issue: msg("single issues"), book: msg("whole books") },
  [msg("Changing language re-baselines monitoring and reloads the chapter index for the new language.")]: {
    issue: msg("Changing language re-baselines monitoring and reloads the list of issues for the new language."),
    book: msg("Changing language re-baselines monitoring and reloads the list of books for the new language."),
  },
  [msg("The series and its chapter index will be removed from Tankarr immediately.")]: {
    issue: msg("The series and its list of issues will be removed from Tankarr immediately."),
    book: msg("The series and its list of books will be removed from Tankarr immediately."),
  },
  // Deleting a file
  [msg("Delete chapter {chapter} file")]: { issue: msg("Delete the file of issue #{chapter}"), book: msg("Delete the file of book {chapter}") },
  [msg("Chapter {chapter} file deleted")]: { issue: msg("The file of issue #{chapter} was deleted"), book: msg("The file of book {chapter} was deleted") },
  [msg("Tankarr will permanently delete the downloaded file for chapter {chapter}{volume} in {language}.")]: {
    issue: msg("Tankarr will permanently delete the downloaded file for issue #{chapter}{volume} in {language}."),
    book: msg("Tankarr will permanently delete the downloaded file for book {chapter}{volume} in {language}."),
  },
  [msg("The chapter records remain in Tankarr, but this deletion cannot be undone. Monitored chapters can be downloaded again later.")]: {
    issue: msg("The issue stays listed in Tankarr, but this deletion cannot be undone. A monitored issue can be downloaded again later."),
    book: msg("The book stays listed in Tankarr, but this deletion cannot be undone. A monitored book can be downloaded again later."),
  },
  // The list of a series
  [msg("Series chapters")]: { issue: msg("Series issues"), book: msg("Series books") },
  [msg("{onDisk} of {total} chapters on disk{reason}.")]: {
    issue: msg("{onDisk} of {total} issues on disk{reason}."),
    book: msg("{onDisk} of {total} books on disk{reason}."),
  },
  [msg("No chapters are indexed.")]: { issue: msg("No issues are listed."), book: msg("No books are listed.") },
  [msg("No chapters match this filter.")]: { issue: msg("No issues match this filter."), book: msg("No books match this filter.") },
  [msg("Interactive search for this volume or chapter")]: {
    issue: msg("Interactive search for this volume or issue"),
    book: msg("Interactive search for this book"),
  },
  // Interactive search
  [msg("Exact chapter")]: { issue: msg("Exact issue"), book: msg("Exact book") },
  [msg("Chapter match")]: { issue: msg("Issue match"), book: msg("Book match") },
  [msg("No verified direct release exposes this chapter yet.")]: {
    issue: msg("No source offers this issue yet."),
    book: msg("No source offers this book yet."),
  },
  [msg("Delete the current file for this chapter and download this release instead")]: {
    issue: msg("Delete the current file for this issue and download this release instead"),
    book: msg("Delete the current file for this book and download this release instead"),
  },
  // Wanted and History
  [msg("Item: Chapters ({count})")]: { issue: msg("Item: Issues ({count})"), book: msg("Item: Books ({count})") },
  [msg("{title}: queued {queued} chapters.")]: { issue: msg("{title}: queued {queued} issues."), book: msg("{title}: queued {queued} books.") },
  [msg("Stop monitoring the whole series {title}? Its other missing chapters and all future chapters will no longer be downloaded.")]: {
    issue: msg("Stop monitoring the whole series {title}? Its other missing issues and all future issues will no longer be downloaded."),
    book: msg("Stop monitoring the whole series {title}? Its other missing books and all future books will no longer be downloaded."),
  },
  [msg("Download anyway: accept this chapter although it is shorter than the series' usual (unreadable strips can never be accepted)")]: {
    issue: msg("Download anyway: accept this issue although it is shorter than the series' usual (unreadable strips can never be accepted)"),
    book: msg("Download anyway: accept this book although it is shorter than the series' usual (unreadable strips can never be accepted)"),
  },
};

/** ``t()`` for a text about chapters, in the word this series uses. */
export function tu(unit: SlotUnit, text: string, params?: Record<string, unknown>): string {
  return t(unit === "chapter" ? text : WORDING[text]?.[unit] ?? text, params);
}
