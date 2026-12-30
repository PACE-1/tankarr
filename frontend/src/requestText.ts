import { languageName } from "./components";
import type { RequestState, TitleRequest } from "./types";
import { t, tn } from "./i18n";

/** "1-3, 7" to [1, 2, 3, 7]; null when it is not a list of volumes. */
export function parseVolumes(text: string): number[] | null {
  const found = new Set<number>();
  // "4 - 5" is one range, and blanks separate as well as commas do.
  for (const part of text.replace(/\s*[-–]\s*/g, "-").split(/[,;\s]+/).filter(Boolean)) {
    const match = /^(\d{1,4})(?:-(\d{1,4}))?$/.exec(part);
    const first = Number(match?.[1]);
    const last = Number(match?.[2] ?? match?.[1]);
    if (!match || first < 1 || last < first) return null;
    for (let number = first; number <= last; number += 1) found.add(number);
  }
  return found.size > 500 ? null : [...found].sort((left, right) => left - right);
}

/** A run of Comic Vine, requested and followed as a whole. */
export function isComicTitle(titleId: string): boolean {
  return titleId.startsWith("cv:");
}

/** [1, 2, 3, 7] to "1-3, 7". */
export function formatVolumes(volumes: number[]): string {
  const ranges: [number, number][] = [];
  for (const volume of volumes) {
    const range = ranges.at(-1);
    if (range && range[1] === volume - 1) range[1] = volume;
    else ranges.push([volume, volume]);
  }
  return ranges.map(([first, last]) => (first === last ? `${first}` : `${first}-${last}`)).join(", ");
}

export function describeWish(request: Pick<TitleRequest, "scope" | "volumes" | "language">): string {
  const wish = request.scope === "all"
    ? t("Whole series")
    : request.scope === "future"
      ? t("New releases only")
      : tn(request.volumes.length, "Volume {volumes}", "Volumes {volumes}", { volumes: formatVolumes(request.volumes) });
  return `${wish} · ${languageName(request.language)}`;
}

export function requestStateLabel(state: RequestState): { label: string; kind: string } {
  switch (state) {
    case "pending": return { label: t("Requested"), kind: "info" };
    case "approved": return { label: t("Approved"), kind: "info" };
    case "following": return { label: t("Following"), kind: "info" };
    case "declined": return { label: t("Declined"), kind: "danger" };
    case "partly_available": return { label: t("Partly available"), kind: "warn" };
    case "available": return { label: t("Available"), kind: "success" };
    case "failed": return { label: t("Failed"), kind: "danger" };
  }
}
