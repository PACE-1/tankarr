import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../api";
import { EmptyState, Spinner, StatusPill, chapterLabel, formatDay, languageName, seriesPath } from "../components";
import { CalendarFeed } from "../components/CalendarFeed";
import { LoadError } from "../components/LoadError";
import type { CalendarEntry } from "../types";
import { locale, msg, t } from "../i18n";

const STATES: Record<CalendarEntry["state"], { label: string; kind: string }> = {
  announced: { label: msg("Announced"), kind: "muted" },
  released: { label: msg("Released"), kind: "muted" },
  wanted: { label: msg("Wanted"), kind: "warn" },
  grabbed: { label: msg("Grabbed"), kind: "info" },
  imported: { label: msg("Imported"), kind: "success" },
  unknown: { label: msg("Unknown"), kind: "muted" },
};

// A day with more books shows these and a button for the rest.
const DAY_ENTRIES = 3;

// Days are compared as text ("2027-03-02") and in UTC, like the server does.
const day = (value: Date) => value.toISOString().slice(0, 10);
const utc = (year: number, month: number, date: number) => new Date(Date.UTC(year, month, date));

/** The weeks that show one month, Monday first. */
export function monthDays(month: string): string[] {
  const [year, number] = month.split("-").map(Number);
  const lead = (utc(year, number - 1, 1).getUTCDay() + 6) % 7;
  const length = utc(year, number, 0).getUTCDate();
  const cells = Math.ceil((lead + length) / 7) * 7;
  return Array.from({ length: cells }, (_, index) => day(utc(year, number - 1, index + 1 - lead)));
}

function shiftMonth(month: string, by: number): string {
  const [year, number] = month.split("-").map(Number);
  return day(utc(year, number - 1 + by, 1)).slice(0, 7);
}

function StatePill({ entry }: { entry: CalendarEntry }) {
  const state = STATES[entry.state];
  return <StatusPill kind={state.kind}>{t(state.label)}</StatusPill>;
}

export default function CalendarPage() {
  const today = day(new Date());
  const [month, setMonth] = useState(today.slice(0, 7));
  const [entries, setEntries] = useState<{ month: string; items: CalendarEntry[] } | null>(null);
  const [upcoming, setUpcoming] = useState<CalendarEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [openDays, setOpenDays] = useState<string[]>([]);
  const days = useMemo(() => monthDays(month), [month]);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const next = new Date(`${today}T00:00:00Z`);
      next.setUTCDate(next.getUTCDate() + 365);
      const [items, coming] = await Promise.all([
        api.calendar(days[0], days[days.length - 1], signal),
        api.calendar(today, day(next), signal),
      ]);
      if (signal?.aborted) return;
      setEntries({ month, items });
      setUpcoming(coming.filter((entry) => entry.state === "announced"));
    } catch (caught) {
      if (!signal?.aborted) setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [days, month, today]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const byDay = useMemo(() => {
    const result = new Map<string, CalendarEntry[]>();
    for (const entry of entries?.month === month ? entries.items : []) {
      result.set(entry.release_date, [...(result.get(entry.release_date) ?? []), entry]);
    }
    return result;
  }, [entries, month]);
  const monthName = new Intl.DateTimeFormat(locale(), { month: "long", year: "numeric", timeZone: "UTC" })
    .format(new Date(`${month}-01T00:00:00Z`));
  const weekday = new Intl.DateTimeFormat(locale(), { weekday: "short", timeZone: "UTC" });

  return (
    <div className="page calendar-page">
      <div className="toolbar">
        <div className="page-heading">
          <h1 className="page-title">{t("Calendar")}</h1>
          <span className="muted small">{t("Release dates from the publishers, in each series' own language")}</span>
        </div>
        <div className="toolbar-group">
          <button type="button" className="btn" aria-label={t("Previous month")} onClick={() => setMonth(shiftMonth(month, -1))}>‹</button>
          <strong className="calendar-month" aria-live="polite">{monthName}</strong>
          <button type="button" className="btn" aria-label={t("Next month")} onClick={() => setMonth(shiftMonth(month, 1))}>›</button>
          <button type="button" className="btn" disabled={month === today.slice(0, 7)} onClick={() => setMonth(today.slice(0, 7))}>{t("Today")}</button>
        </div>
      </div>

      {error ? <LoadError message={error} retryLabel={t("Retry calendar")} retry={() => void load()} loading={loading} hasData={entries !== null} /> : null}

      <div className="calendar-weekdays" aria-hidden="true">
        {days.slice(0, 7).map((value) => <span key={value}>{weekday.format(new Date(`${value}T00:00:00Z`))}</span>)}
      </div>
      <ol className="calendar-grid" aria-label={monthName} aria-busy={loading}>
        {days.map((value) => {
          const items = byDay.get(value) ?? [];
          const open = openDays.includes(value) || items.length <= DAY_ENTRIES;
          return (
            <li key={value} className={[
              "calendar-day",
              value.startsWith(month) ? "" : "calendar-outside",
              value === today ? "calendar-today" : "",
              items.length ? "" : "calendar-empty",
            ].filter(Boolean).join(" ")}>
              <time dateTime={value} aria-label={formatDay(value)}>{Number(value.slice(8))}</time>
              {(open ? items : items.slice(0, DAY_ENTRIES)).map((entry) => (
                <a key={`${entry.manga_id}:${entry.volume}`} href={seriesPath(entry.manga_id)} className={`calendar-entry calendar-${entry.state}`}>
                  <span>{entry.title}</span>
                  <span className="muted small">{chapterLabel(entry.volume, null)} · {t(STATES[entry.state].label)}</span>
                </a>
              ))}
              {items.length > DAY_ENTRIES ? (
                <button type="button" className="calendar-more" aria-expanded={open} onClick={() => setOpenDays((current) => open ? current.filter((item) => item !== value) : [...current, value])}>
                  {open ? t("Show fewer") : t("+{count} more", { count: items.length - DAY_ENTRIES })}
                </button>
              ) : null}
            </li>
          );
        })}
      </ol>
      <ul className="calendar-legend" aria-label={t("Legend")}>
        {Object.entries(STATES).filter(([state]) => state !== "unknown").map(([state, { label }]) => (
          <li key={state} className={`calendar-${state}`}>{t(label)}</li>
        ))}
      </ul>

      <h2>{t("Upcoming")}</h2>
      {upcoming === null ? (loading ? <Spinner /> : null) : upcoming.length === 0 ? (
        <EmptyState icon="calendar" title={t("No announced volumes")} hint={t("Dates appear here as soon as a publisher announces the next volume of a series in your library.")} />
      ) : (
        <ul className="calendar-upcoming">
          {upcoming.map((entry) => (
            <li key={`${entry.manga_id}:${entry.volume}`}>
              <time dateTime={entry.release_date}>{formatDay(entry.release_date)}</time>
              <a href={seriesPath(entry.manga_id)}>{entry.title}</a>
              <span className="muted">{chapterLabel(entry.volume, null)} · {languageName(entry.language)}</span>
              <StatePill entry={entry} />
            </li>
          ))}
        </ul>
      )}
      <CalendarFeed />
    </div>
  );
}
