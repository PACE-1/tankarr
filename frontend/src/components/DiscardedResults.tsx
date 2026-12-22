import { t, tn } from "../i18n";

const reasonLabel = (reason: string): string => {
  switch (reason) {
    case "unreadable result": return t("unreadable result");
    case "torrent without an info hash or magnet link": return t("torrent without an info hash or magnet link");
    case "no usable download link": return t("no usable download link");
    case "not in English": return t("not in English");
    case "outside the selected categories": return t("outside the selected categories");
    case "outside the selected indexers": return t("outside the selected indexers");
    case "duplicate of another result": return t("duplicate of another result");
    case "over the result limit": return t("over the result limit");
    default: return reason;
  }
};

/** What the indexers returned and the list does not show, with the reason. */
export function DiscardedResults({ discarded }: { discarded?: Record<string, number> }) {
  const entries = Object.entries(discarded ?? {})
    .filter(([, count]) => count > 0)
    .sort((left, right) => right[1] - left[1]);
  if (!entries.length) return null;
  const total = entries.reduce((sum, [, count]) => sum + count, 0);
  return (
    <p className="muted small">
      {tn(total, "{count} result left out", "{count} results left out")}
      {": "}
      {entries.map(([reason, count]) => `${count} ${reasonLabel(reason)}`).join(", ")}
    </p>
  );
}
