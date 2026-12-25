import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Icon, formatDate, useApp } from "../components";
import { t } from "../i18n";
import type { PendingRelease } from "../types";

/** Releases that wait for a better one while the delay in Settings runs. */
export default function PendingReleases({ onGrabbed }: { onGrabbed?: () => void }) {
  const { notify } = useApp();
  const [items, setItems] = useState<PendingRelease[]>([]);
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    try {
      setItems(await api.pendingReleases());
    } catch {
      // The rest of the page reports an unreachable server.
    }
  }, []);
  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 60_000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const run = async (action: () => Promise<unknown>, success: string) => {
    setBusy(true);
    try {
      await action();
      notify("success", success);
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
      await refresh();
    }
  };

  if (!items.length) return null;
  return (
    <section className="panel" aria-label={t("Waiting for a better release")}>
      <h2>{t("Waiting for a better release")}</h2>
      <p className="muted">{t("When the first release of a book or chapter is due, the best one is grabbed.")}</p>
      <ul className="alert-list">
        {items.map((item) => (
          <li key={item.id} className="alert-row">
            <div>
              <strong>{item.title}</strong>
              <div className="muted small">
                {[item.manga_title, item.indexer, t("due {date}", { date: formatDate(item.due_at) })].filter(Boolean).join(" · ")}
              </div>
            </div>
            <button type="button" className="btn btn-small" disabled={busy} aria-label={t("Grab {title} now", { title: item.title })}
              onClick={() => void run(async () => { await api.grabPendingRelease(item.id); onGrabbed?.(); }, t("Release grabbed."))}>
              <Icon name="download" /> {t("Grab now")}
            </button>
            <button type="button" className="btn btn-small" disabled={busy} aria-label={t("Drop {title}", { title: item.title })}
              onClick={() => void run(() => api.dropPendingRelease(item.id), t("Release dropped. Automatic searches will not take it."))}>
              {t("Drop")}
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
