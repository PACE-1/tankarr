import { type ReactNode, useCallback, useEffect, useState } from "react";
import { api } from "../api";
import {
  Cover,
  Icon,
  LANGUAGES,
  Spinner,
  StatusPill,
  formatDay,
  seriesPath,
  titlePath,
  useApp,
} from "../components";
import type { DiscoverList, DiscoverTitle, MangaSummary } from "../types";
import { AddModal } from "../pages/AddPage";
import { RequestDialog, useRequestOptions } from "./RequestDialog";
import { requestStateLabel } from "../requestText";
import { ArrowRow } from "./ArrowRow";
import { workYears } from "../workYears";
import { t, tn } from "../i18n";

/** One list of titles, reloaded when `row` changes. */
export function useDiscoverRow(row: string) {
  const [list, setList] = useState<DiscoverList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setList(null);
    setError(null);
    api
      .discover(row, controller.signal)
      .then((value) => { if (!controller.signal.aborted) setList(value); })
      .catch((caught) => {
        if (!controller.signal.aborted) setError(caught instanceof Error ? caught.message : String(caught));
      });
    return () => controller.abort();
  }, [row, attempt]);
  return { list, error, retry: useCallback(() => setAttempt((value) => value + 1), []) };
}

/** The dialog behind the button of a title, and what was added or requested
 * from here: Add New for an administrator, a request for everybody else. */
export function useAddTitle() {
  const { health, refreshJobs } = useApp();
  const options = useRequestOptions();
  const [selected, setSelected] = useState<DiscoverTitle | null>(null);
  const [changed, setChanged] = useState<Record<string, Partial<DiscoverTitle>>>({});
  const enabled = health?.search_languages?.length ? health.search_languages : ["en"];
  const preferred = health?.default_language ?? "";
  const change = (id: string, change: Partial<DiscoverTitle>) => {
    setChanged((current) => ({ ...current, [id]: change }));
    setSelected(null);
  };
  const dialog = !selected ? null : options ? (
    <RequestDialog
      work={selected}
      options={options}
      onClose={() => setSelected(null)}
      onRequested={(request) => change(selected.id, { title_state: request.state })}
    />
  ) : !health ? null : (
    // Opened once the default language is known, never on a guess.
    <AddModal
      work={selected as MangaSummary}
      initialLanguage={enabled.includes(preferred) ? preferred : enabled[0]}
      languageOptions={LANGUAGES.filter(([code]) => enabled.includes(code))}
      onClose={() => setSelected(null)}
      onAdded={async (mangaId) => {
        change(selected.id, { in_library: true, library_manga_id: mangaId });
        await refreshJobs();
      }}
    />
  );
  const current = <T extends DiscoverTitle>(work: T): T => ({ ...work, ...changed[work.id] });
  return { dialog, add: setSelected, current };
}

/** The one button of a title. What a user may do with it is decided here. */
export function TitleAction({ work, onAdd }: { work: DiscoverTitle; onAdd: (work: DiscoverTitle) => void }) {
  if (useRequestOptions()) return <RequestAction work={work} onRequest={onAdd} />;
  if (work.in_library && work.library_manga_id) {
    return (
      <a className="btn" href={seriesPath(work.library_manga_id)} aria-label={t("Open {title}", { title: work.title })}>
        <Icon name="library" /> {t("Open")}
      </a>
    );
  }
  // Not matched to the catalogue yet: its own page matches it first.
  if (!work.external_id) return <span className="muted small">{t("Not matched yet. Open the title first.")}</span>;
  return (
    <button type="button" className="btn btn-primary" aria-label={t("Add {title}", { title: work.title })} onClick={() => onAdd(work)}>
      <Icon name="add" /> {t("Add")}
    </button>
  );
}

/** The state of a title for a requester, with what they can do about it. */
function RequestAction({ work, onRequest }: { work: DiscoverTitle; onRequest: (work: DiscoverTitle) => void }) {
  const state = work.title_state ? requestStateLabel(work.title_state) : null;
  // Waiting, or complete: there is nothing more to ask for.
  const settled = work.title_state === "pending" || work.title_state === "available";
  return (
    <div className="title-request">
      {state ? <StatusPill kind={state.kind}>{state.label}</StatusPill> : null}
      {work.library_manga_id ? (
        <a className="btn" href={seriesPath(work.library_manga_id)} aria-label={t("Open {title}", { title: work.title })}>
          <Icon name="library" /> {t("Open")}
        </a>
      ) : null}
      {work.external_id && !settled ? (
        <button
          type="button"
          className={`btn${work.library_manga_id ? "" : " btn-primary"}`}
          aria-label={work.library_manga_id ? t("Request more of {title}", { title: work.title }) : t("Request {title}", { title: work.title })}
          onClick={() => onRequest(work)}
        >
          <Icon name="add" /> {work.library_manga_id ? t("Request more") : t("Request")}
        </button>
      ) : null}
    </div>
  );
}

/** Covers side by side: the row scrolls, the page does not. */
export function TitleStrip({ works, onAdd, note, extra, label }: {
  works: DiscoverTitle[];
  onAdd: (work: DiscoverTitle) => void;
  note?: (work: DiscoverTitle) => string | null;
  /** Shown below the button of a title. */
  extra?: (work: DiscoverTitle) => ReactNode;
  label: string;
}) {
  return (
    <ArrowRow className="discover-strip" label={label}>
      {works.map((work) => {
        const line = note?.(work)
          ?? (work.next_volume
            ? t("Volume {number} · {date}", { number: work.next_volume.number, date: formatDay(work.next_volume.release_date) })
            : null);
        return (
          <li key={work.id} className="discover-card">
            <a className="poster-card" href={titlePath(work.id)} title={work.title}>
              <div className="poster-frame">
                <Cover url={work.cover_url} title="" className="poster-image" />
                {work.work_type ? <span className="poster-category">{work.work_type}</span> : null}
              </div>
              <span className="poster-title">{work.title}</span>
              <span className="poster-byline">
                <span className="poster-author">{line ?? work.authors.join(", ")}</span>
                <span className="poster-year">{workYears(work as MangaSummary).label}</span>
              </span>
            </a>
            <TitleAction work={work} onAdd={onAdd} />
            {extra?.(work)}
          </li>
        );
      })}
    </ArrowRow>
  );
}

/** What a list says when it is loading, failed, incomplete or empty. */
export function ListState({ list, error, retry, empty }: {
  list: DiscoverList | null;
  error: string | null;
  retry: () => void;
  empty: string | null;
}) {
  if (!error && !list) return <Spinner />;
  const missing = error ?? [
    list?.unavailable.length
      ? t("{sources} did not answer in time, so titles may be missing.", { sources: list.unavailable.join(", ") })
      : null,
    list?.unrated
      ? tn(list.unrated, "{count} title is hidden until its content rating is known.", "{count} titles are hidden until their content rating is known.")
      : null,
    // After a failure the server waits a minute before it asks again (RETRY_AFTER in tankarr/discovery.py).
    list?.unavailable.length ? t("Try again in a minute.") : null,
  ].filter(Boolean).join(" ");
  return (
    <>
      {missing ? (
        <div className="banner banner-warn" role="status">
          <span>{missing}</span>
          <button type="button" className="btn" onClick={retry}>{t("Retry")}</button>
        </div>
      ) : null}
      {list && empty ? <p className="muted">{empty}</p> : null}
    </>
  );
}

export function RatingPill({ rating }: { rating: number | null | undefined }) {
  return rating ? <StatusPill kind="info">{rating.toFixed(1)}</StatusPill> : null;
}
