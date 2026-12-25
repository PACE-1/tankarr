import { useEffect, useState } from "react";
import { api } from "../api";
import { StatusPill, formatDate } from "../components";
import { t } from "../i18n";
import type { SlotEvent } from "../types";

const KINDS: Record<SlotEvent["event"], "success" | "warn" | "danger" | "muted"> = {
  found: "muted",
  rejected: "muted",
  grabbed: "warn",
  failed: "danger",
  imported: "success",
  upgraded: "success",
};

function eventLabel(event: SlotEvent["event"]): string {
  return {
    found: t("Found"),
    rejected: t("Rejected"),
    grabbed: t("Grabbed"),
    failed: t("Failed"),
    imported: t("Imported"),
    upgraded: t("Upgraded"),
  }[event];
}

/** What happened so far to one book or chapter. */
export function SlotHistory({ mangaId, chapter, volume }: {
  mangaId: string;
  chapter: string | null;
  volume: string | null;
}) {
  const [events, setEvents] = useState<SlotEvent[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setEvents(null);
    setError(null);
    void api.slotHistory(mangaId, chapter, volume, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setEvents(result.events);
      })
      .catch((caught) => {
        if (!controller.signal.aborted) setError(String(caught));
      });
    return () => controller.abort();
  }, [mangaId, chapter, volume]);

  if (error) return <p className="muted small">{error}</p>;
  if (events === null) return null;
  if (!events.length) return <p className="muted small">{t("Nothing has happened to this item yet.")}</p>;
  return (
    <ul className="muted small">
      {events.map((item) => (
        <li key={item.id}>
          {formatDate(item.at)} <StatusPill kind={KINDS[item.event]}>{eventLabel(item.event)}</StatusPill>{" "}
          {[item.release_title, item.source, item.detail].filter(Boolean).join(" · ")}
          {item.times > 1 ? ` · ${t("seen {count} times", { count: item.times })}` : ""}
        </li>
      ))}
    </ul>
  );
}
