import { t } from "./i18n";
import type { Chapter, TorrentRelease } from "./types";

type Offer = Pick<TorrentRelease, "title" | "decision"> & { source: string };

/** Whether the automatic rules reject an indexer release. */
export const isRejected = (release: Pick<TorrentRelease, "decision">) =>
  release.decision?.accepted === false;

/** Ask before a rejected release is grabbed: its number can be right and its
 *  work wrong, and the import files it in this series. */
export function confirmRejected({ title, source, decision }: Offer): boolean {
  if (decision?.accepted !== false) return true;
  return window.confirm(
    t("“{title}” from {source} is rejected by the automatic rules: {reason}. It can be a different work, and its files would be added to this series. Grab it anyway?", {
      title, source, reason: decision.reasons.join(" · "),
    }),
  );
}

/** What to say first about a source release that the rules refuse, or "". */
export function refusedSource(release: Chapter, chapter: string): string {
  if (!release.selection?.rejected) return "";
  return t("{chapter} from {source} is rejected by the automatic rules: {reason}.", {
    chapter,
    source: release.source_name || release.provider,
    reason: release.selection.reasons.join(" · "),
  });
}
