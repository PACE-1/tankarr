import { useEffect, useRef, useState } from "react";
import { api, request } from "../api";
import { Cover, Icon, LANGUAGES, navigate, Spinner, StatusPill, useAppActions } from "../components";
import { t, tn } from "../i18n";
import type { DiscoverTitle, Manga, RequestState } from "../types";
import { TitleAction } from "./DiscoverTitles";
import { ComicLanguageWarning, RequestDialog, useRequestOptions } from "./RequestDialog";

export type ComicRun = {
  id: string;
  /** What a request names it by. */
  title_id?: string;
  /** For a requester: what became of the run. */
  title_state?: RequestState | null;
  title: string;
  year: number | null;
  /** The year that was searched, when the catalogue dates this run one off. */
  asked_year?: number | null;
  publisher: string | null;
  /** Empty when the publisher does not tell. */
  original_language?: string | null;
  issue_count: number;
  description: string;
  cover_url: string | null;
  numbered_from_one: boolean;
  /** Books that collect the issues of another run. */
  collected?: boolean;
  library_manga_id: string | null;
  /** The library has another run of this name and year. */
  shares_title: boolean;
  content_rating: string | null;
};

const SHOWN = 6;

/** A run as the button and the dialog of a requested title know it. */
function asTitle(run: ComicRun): DiscoverTitle & Pick<ComicRun, "collected"> {
  const id = run.title_id ?? `cv:${run.id}`;
  return { ...run, id, external_id: id, authors: [] } as unknown as DiscoverTitle & Pick<ComicRun, "collected">;
}

/** Comic runs for the search of Add New, which MangaBaka mostly does not carry.
 * An administrator adds one, a requester asks for it. */
export function ComicResults({ query, language, showAdult: adultShown }: { query: string; language: string; showAdult: boolean }) {
  const requester = useRequestOptions();
  const [reading, setReading] = useState(language);
  const [adultAsked, setAdultAsked] = useState(false);
  const [wanted, setWanted] = useState<ComicRun | null>(null);
  // The server leaves adult runs out for a requester who did not ask for them.
  const [withheld, setWithheld] = useState(0);
  const showAdult = requester ? adultAsked : adultShown;
  const askAdult = requester !== null && adultAsked;
  const { notify } = useAppActions();
  const [runs, setRuns] = useState<ComicRun[] | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [all, setAll] = useState(false);
  const [adding, setAdding] = useState<string | null>(null);
  // Counts searches and leaving, so a late answer knows it is not awaited.
  const visit = useRef(0);

  useEffect(() => {
    const controller = new AbortController();
    setAdding(null);
    setRuns(null);
    setFailed(null);
    setAll(false);
    setWanted(null);
    request<{ results: ComicRun[]; hidden_adult?: number }>(`/api/search/comics?q=${encodeURIComponent(query)}${askAdult ? "&adult=true" : ""}`, { signal: controller.signal })
      .then((response) => {
        if (controller.signal.aborted) return;
        setRuns(response.results ?? []);
        setWithheld(response.hidden_adult ?? 0);
      })
      .catch((caught) => {
        if (!controller.signal.aborted) setFailed(caught instanceof Error ? caught.message : String(caught));
      });
    return () => {
      controller.abort();
      visit.current += 1;
    };
  }, [query, askAdult]);

  const add = async (run: ComicRun) => {
    setAdding(run.id);
    const started = visit.current;
    let follow = run.numbered_from_one && !run.shares_title;
    try {
      const work = {
        title: run.title,
        year: run.year ?? undefined,
        work_type: "Comic",
        original_language: run.original_language ?? null,
        language: reading,
        expected_unit: "issues",
        expected_book_count: run.issue_count,
        description: run.description,
        // With other numbering the list of issues comes first, and releases
        // do not tell runs of one name and year apart: want none yet.
        monitor_mode: follow ? "all" : "none",
      };
      const added = await request<Manga>("/api/manga/manual", { method: "POST", body: JSON.stringify(work) });
      notify("success", t("{title} added.", { title: added.title }));
      if (run.shares_title) notify("error", t("The library has another run with this name and year. Nothing is downloaded until you choose."));
      // Covers and issue details come with the Comic Vine identity.
      await request(`/api/manga/${encodeURIComponent(added.id)}/metadata/correlations`, {
        method: "PUT",
        body: JSON.stringify({ correlations: { comicvine: run.id } }),
      }).catch((caught) => {
        notify("error", caught instanceof Error ? caught.message : String(caught));
      });
      if (!follow && !run.shares_title) {
        // An issue #0, or a run that starts at #789: the list says which there are.
        const known = await request<Manga>(`/api/manga/${encodeURIComponent(added.id)}`).catch(() => null);
        if (known?.metadata?.issue_numbers?.length) {
          await api.updateManga(added.id, { monitor_mode: "all" });
          follow = true;
        } else notify("error", t("The issues of this run are not numbered from 1, and Comic Vine did not list them. Nothing is downloaded until you choose."));
      }
      // Every issue is Wanted now. Look for them at once, without holding the page.
      if (follow) void request(`/api/manga/${encodeURIComponent(added.id)}/search`, { method: "POST" }).catch((caught) => {
        notify("error", caught instanceof Error ? caught.message : String(caught));
      });
      if (visit.current === started) navigate(`/series/${encodeURIComponent(added.id)}`);
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
      if (visit.current === started) setAdding(null);
    }
  };

  if (failed !== null) {
    return (
      <div className="banner banner-warn">
        <Icon name="alert" /> {failed}
      </div>
    );
  }
  if (runs === null) return <Spinner />;
  if (runs.length === 0 && !withheld && !askAdult) return null;
  const shown = showAdult ? runs : runs.filter((run) => !run.content_rating);
  const hidden = runs.length - shown.length + withheld;
  return (
    <section>
      <h2>{t("Comics")}</h2>
      {!requester && language !== "en" ? (
        <div className="form-row">
          <label htmlFor="comic-language">{t("Reading language")}</label>
          <select id="comic-language" className="input" value={reading} disabled={adding !== null} onChange={(event) => setReading(event.target.value)}>
            {LANGUAGES.filter(([code]) => code === language || code === "en").map(([code, label]) => <option key={code} value={code}>{t(label)}</option>)}
          </select>
          <ComicLanguageWarning language={reading} />
        </div>
      ) : null}
      <div className="result-list">
        {(all ? shown : shown.slice(0, SHOWN)).map((run) => (
          <div key={run.id} className={`result-card ${run.library_manga_id ? "result-card-existing" : ""}`}>
            <Cover url={run.cover_url} title={run.title} className="result-cover" />
            <div className="result-body">
              <div className="result-title-row">
                <h3>{run.title}</h3>
                <StatusPill kind="muted">{run.collected ? t("Collected edition") : t("Comic")}</StatusPill>
              </div>
              <div className="muted small">
                {[run.publisher, run.collected ? tn(run.issue_count, "{count} book", "{count} books") : tn(run.issue_count, "{count} issue", "{count} issues")].filter(Boolean).join(" · ")}
              </div>
              {run.asked_year ? (
                <p className="small">{t("Comic Vine dates this run {year}, not {asked}. A run that begins at the end of a year is often dated the next one.", { year: run.year, asked: run.asked_year })}</p>
              ) : null}
              <p className="result-description">{run.description || t("No description available.")}</p>
            </div>
            <div className="result-actions">
              {requester ? (
                <TitleAction work={asTitle(run)} onAdd={() => setWanted(run)} />
              ) : run.library_manga_id ? (
                <a className="btn" href={`#/series/${run.library_manga_id}`}>
                  <Icon name="library" /> {t("Open")}
                </a>
              ) : (
                <button type="button" className="btn btn-primary" disabled={adding !== null} aria-busy={adding === run.id} onClick={() => void add(run)}>
                  {adding === run.id ? <Spinner /> : <Icon name="add" />} {t("Add")}
                </button>
              )}
            </div>
          </div>
        ))}
      </div>
      {!all && shown.length > SHOWN ? (
        <button type="button" className="btn" onClick={() => setAll(true)}>{t("Show all")}</button>
      ) : null}
      {hidden ? <p className="muted small">{tn(hidden, "{count} adult comic is hidden.", "{count} adult comics are hidden.")}</p> : null}
      {requester && (hidden || askAdult) ? (
        <label className="checkbox-row">
          <input type="checkbox" checked={adultAsked} onChange={(event) => setAdultAsked(event.target.checked)} />
          {t("Show adult comics")}
        </label>
      ) : null}
      <p className="muted small">
        {t("Comic data: Comic Vine.")}
        {showAdult ? null : <> {t("Comic Vine has no age ratings: only comics whose description or publisher says so are hidden as adult.")}</>}
      </p>
      {wanted && requester ? (
        <RequestDialog
          work={asTitle(wanted)}
          options={requester}
          onClose={() => setWanted(null)}
          onRequested={(made) => {
            setRuns((current) => current?.map((run) => run.id === wanted.id ? { ...run, title_state: made.state } : run) ?? null);
            setWanted(null);
          }}
        />
      ) : null}
    </section>
  );
}
