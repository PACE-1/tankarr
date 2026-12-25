import { useEffect, useState } from "react";
import { api } from "../api";
import { useAppActions } from "../components";
import { serverUrl } from "../serverUrl";
import { t } from "../i18n";

/** The address a calendar application subscribes to; off until asked for. */
export function CalendarFeed() {
  const { notify } = useAppActions();
  const [key, setKey] = useState<string | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api.calendarFeed().then((result) => { if (!cancelled) setKey(result.key); }).catch(() => undefined);
    return () => { cancelled = true; };
  }, []);

  const change = async (action: () => Promise<{ key: string | null }>) => {
    setBusy(true);
    try {
      setKey((await action()).key);
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  if (key === undefined) return null;
  const address = key ? `${window.location.origin}${serverUrl("/api/calendar.ics")}?key=${key}` : "";
  return (
    <details className="calendar-feed">
      <summary>{t("Subscribe in a calendar application")}</summary>
      <p className="muted small">{t("Anyone with this address can read the titles and release dates of your library, and nothing else. A new address stops the old one.")}</p>
      {key ? (
        <div className="form-row">
          <code className="api-key-value" aria-label={t("Calendar feed address")}>{address}</code>
          <button type="button" className="btn btn-small" disabled={busy} onClick={() => void change(api.renewCalendarFeed)}>{t("New address")}</button>
          <button type="button" className="btn btn-small" disabled={busy} onClick={() => void change(api.disableCalendarFeed)}>{t("Turn off")}</button>
        </div>
      ) : (
        <button type="button" className="btn" disabled={busy} onClick={() => void change(api.renewCalendarFeed)}>{t("Create address")}</button>
      )}
    </details>
  );
}
