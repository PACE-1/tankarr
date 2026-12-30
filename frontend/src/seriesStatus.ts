import type { BoundaryMapReport, LibraryCountSummary, Manga, SeriesUnits } from "./types";
import { msg, t, tn } from "./i18n";
import { seriesCounts } from "./seriesCounts";
import { seriesSlotUnit, tu, type SlotUnit } from "./slotUnit";

export { seriesCounts };

export type SeriesStatusBadge = {
  key:
    | "continuing"
    | "hiatus"
    | "ended"
    | "unknown"
    | "up_to_date"
    | "missing"
    | "missing_indexing"
    | "missing_both";
  label: string;
  kind: "success" | "info" | "warn" | "danger" | "muted";
  title: string;
};

export function publicationStatus(manga: Manga): SeriesStatusBadge {
  const slot = seriesSlotUnit(manga);
  const manual = manga.status_override;
  const value = (
    manga.publication?.status || manual || manga.metadata?.status || manga.status || ""
  )
    .trim()
    .toLocaleLowerCase();
  const manualTitle = manual ? t("Manually set.") + " " : "";

  if (
    [
      "ended",
      "completed",
      "complete",
      "finished",
      "abandoned",
      "dropped",
      "cancelled",
      "canceled",
      "discontinued",
    ].includes(value)
  ) {
    return {
      key: "ended",
      // A finished work is good news, not a caveat: the library can be
      // complete and stay complete.
      label: t("Ended"),
      kind: "success",
      title: `${manualTitle}${tu(slot, "No new chapters are expected from this work.")}`,
    };
  }
  const paused =
    manga.publication?.paused ?? ["hiatus", "on_hiatus", "paused"].includes(value);
  if (paused) {
    const names: Record<string, string> = {
      mangabaka: "MangaBaka",
      myanimelist: "MyAnimeList",
      mangaupdates: "MangaUpdates",
      official: t("the official platform"),
      manual: t("you"),
      metadata: t("the catalogue"),
      provider: t("the source"),
    };
    const reporters = (manga.publication?.pause_sources ?? [])
      .map((source) => names[source] ?? source)
      .join(", ");
    return {
      key: "hiatus",
      label: t("Hiatus"),
      kind: "warn",
      title: `${manualTitle}${tu(slot, "Publication is paused according to {reporters}. Monitoring continues and the work is rechecked on every refresh; no new chapters are expected until it resumes.", { reporters: reporters || t("the catalogue") })}`,
    };
  }
  if (["ongoing", "continuing", "publishing", "releasing"].includes(value)) {
    return {
      key: "continuing",
      label: t("Continuing"),
      kind: "info",
      title: `${manualTitle}${tu(slot, "Future chapters may still be released.")}`,
    };
  }
  return {
    key: "unknown",
    label: t("Status unknown"),
    kind: "muted",
    title: tu(slot, "Tankarr cannot yet determine whether future chapters are expected."),
  };
}

export function countNoun(unit: LibraryCountSummary["unit"], count: number) {
  const labels = {
    chapter: [msg("chapter"), msg("chapters")],
    volume: [msg("volume"), msg("volumes")],
    issue: [msg("issue"), msg("issues")],
    book: [msg("book"), msg("books")],
  } as const;
  return t(labels[unit][count === 1 ? 0 : 1]);
}

/** What the counts of a series are said to be: a comic counts issues or books. */
export function countUnit(manga: Manga): LibraryCountSummary["unit"] | SlotUnit {
  const { unit } = seriesCounts(manga);
  return unit === "chapter" ? seriesSlotUnit(manga) : unit;
}

export function libraryStatus(manga: Manga): SeriesStatusBadge {
  const slot = seriesSlotUnit(manga);
  const indexingVolumes = manga.library_status?.missing_indexing_volumes ?? [];
  const indexingTitle = indexingVolumes.length
    ? t("Books without a chapter index: {volumes}.", {
        volumes: indexingVolumes.join(", "),
      })
    : "";
  const summary = seriesCounts(manga);
  const total = summary.total_count;
  const downloaded = summary.downloaded_count;
  const missing = summary.missing_count;
  const unit = countUnit(manga);
  const noun = countNoun(unit, total);
  const source = summary.source ? " " + t("according to {source}", { source: summary.source }) : "";
  const counted = { downloaded, total, noun, source };
  const count = summary.reference_kind === "available"
    ? t("{downloaded} of {total} available {noun}{source}", counted)
    : summary.expected_count !== null
      ? t("{downloaded} of {total} expected {noun}{source}", counted)
      : t("{downloaded} of {total} currently indexed {noun}{source}", counted);

  if (manga.library_status_override === "up_to_date" && total > 0) {
    const suppressed = summary.raw_missing_count ?? Math.max(0, total - downloaded);
    return {
      key: "up_to_date",
      label: t("Up to date"),
      kind: "success",
      title: suppressed
        ? t("Manually marked up to date. {downloaded} of {total} {noun} are imported; {suppressed} remain absent and are excluded from Missing and Wanted until Automatic is restored.", { downloaded, total, noun, suppressed })
        : t("Manually marked up to date. All {total} {noun} are already imported.", { total, noun }),
    };
  }

  if (total === 0) {
    return {
      key: "missing",
      label: t("Missing"),
      kind: "warn",
      title: t("No {noun} are currently available from the configured sources.", { noun: countNoun(unit, 0) }),
    };
  }
  if (missing > 0 && indexingVolumes.length > 0) {
    return {
      key: "missing_both",
      label: t("{count} missing + index", { count: missing }),
      kind: "warn",
      title:
        t("{count} imported; {missing} still missing from the managed library.", {
          count,
          missing,
        }) +
        " " +
        indexingTitle,
    };
  }
  if (missing > 0) {
    return {
      key: "missing",
      label: tn(missing, "{count} missing", "{count} missing"),
      kind: "warn",
      title: t("{count} imported; {missing} still missing from the managed library.", { count, missing }) + (
        summary.unindexed_missing_count
          ? " " + t("{indexed} can be matched to the current provider index; {unindexed} are not exposed there.", { indexed: summary.indexed_missing_count, unindexed: summary.unindexed_missing_count })
          : ""
      ),
    };
  }
  if (summary.short_of_books) {
    // The catalogues agree on the books; a book holds several chapters, so a
    // library with no more chapters than the work has books is short however
    // few chapters the sources index (Moonlight Mile: 24 indexed, 24 books).
    const books = summary.volume_progress?.expected ?? 0;
    return {
      key: "missing",
      label: t("{count} indexed", { count: downloaded }),
      kind: "warn",
      title: t("{count}. How many {noun} the work has is not corroborated, but the catalogues agree it runs to {books} books: {downloaded} {noun} cannot be all of it. The sources index no more; the rest has to come from elsewhere.", { count, noun, books, downloaded }),
    };
  }
  if (indexingVolumes.length > 0) {
    // Secondary: the books are all here, only their chapter jumps are not.
    return {
      key: "missing_indexing",
      label: t("No chapter index"),
      kind: "info",
      title:
        indexingTitle +
        " " +
        t("The books themselves are imported; only their chapter navigation is missing."),
    };
  }
  if (summary.reference_unknown) {
    return {
      key: "unknown",
      label: tu(slot, "Indexed chapters present"),
      kind: "info",
      title: tu(slot, "All {total} currently indexed {noun} are imported. The complete chapter count and numbering have not been verified.", { total, noun }),
    };
  }
  return {
    key: "up_to_date",
    label: t("Up to date"),
    kind: "success",
    title: summary.reference_kind === "available"
      ? t("All {total} available {noun} are imported. Up to date with the known releases; publication may continue.", { total, noun })
      : summary.expected_count !== null
        ? t("All {total} expected {noun} are imported.", { total, noun })
        : t("All {total} currently indexed {noun} are imported.", { total, noun }),
  };
}

const COUNT_SOURCES: Record<string, string> = {
  "manual edition override": msg("set by you"),
  "manual edition": msg("set by you"),
  "edition on disk": msg("edition on disk"),
  "publisher releases": msg("publisher's release list"),
  "complete read chapter map": msg("chapter map of the books"),
  mangabaka: "MangaBaka",
  anilist: "AniList",
  myanimelist: "MyAnimeList",
  mangaupdates: "MangaUpdates",
  mangadex: "MangaDex",
  kitsu: "Kitsu",
  suwayomi: "Suwayomi",
};

/** Who says how many books or chapters there are: "VIZ English edition". */
export function expectedCountSource(manga: Manga): string | null {
  const { source, expected_count, reference_unknown } = seriesCounts(manga);
  if (!source || expected_count === null || reference_unknown || source === "available sources") return null;
  const publisher = manga.metadata?.managed_edition?.publisher;
  if (publisher && source === `${publisher} edition`) return t("{publisher} English edition", { publisher });
  const name = (value: string) => (COUNT_SOURCES[value] ? t(COUNT_SOURCES[value]) : value);
  // "consensus:mangabaka,anilist": the catalogues that agree.
  if (source.startsWith("consensus:")) return source.slice(10).split(",").map((item) => name(item.trim())).join(", ");
  if (source.startsWith("catalogue ")) return t("work catalogue");
  return name(source);
}

/** Why Tankarr does not search this series by itself, or null when it does. */
export function automaticSearchNotice(manga: Manga): string | null {
  const slot = seriesSlotUnit(manga);
  if (manga.status_override === "ended") {
    return t("Automatic searches and refreshes are off: the publication status was set to Ended by hand. To turn them on again, choose Automatic under Edit.");
  }
  if (manga.library_status_override === "up_to_date") {
    return t("Automatic searches are off: the library status was set to Up to date by hand, so nothing counts as missing. To turn them on again, choose Automatic under Edit.");
  }
  if (manga.monitor_mode === "none") {
    return tu(slot, "Automatic searches are off for this series: its monitoring is Manual. Only books and chapters you monitor yourself are searched.");
  }
  if (manga.monitor_mode === "on_completion") {
    return tu(slot, "Automatic searches start when the work is completed: until then only books and chapters you monitor yourself are searched.");
  }
  return null;
}

/**
 * Only the operator can say which chapters belong to which book: every source
 * answered, none has a map, and chapters on disk wait to become books.
 */
export function needsBoundaryMap(units: SeriesUnits, lookup?: BoundaryMapReport | null): boolean {
  const confidence = units.map_confidence;
  if (!confidence || !["none", "estimated"].includes(confidence.level) || confidence.hint_sources.length) return false;
  if (!lookup || !Object.values(lookup.outcomes).every((outcome) => outcome === "none" || outcome === "skipped")) return false;
  return units.unassigned_chapters.some((chapter) => chapter.downloaded) ||
    units.books.some((book) => !book.owned && book.downloaded_chapter_count > 0);
}
