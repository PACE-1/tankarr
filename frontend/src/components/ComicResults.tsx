import { useEffect, useRef, useState } from "react";
import { api, request } from "../api";
import { Cover, Icon, navigate, Spinner, StatusPill, useAppActions } from "../components";
import { t, tn } from "../i18n";
import type { Manga } from "../types";

export type ComicRun = {
  id: string;
  title: string;
  year: number | null;
  /** The year that was searched, when the catalogue dates this run one off. */
  asked_year?: number | null;
  publisher: string | null;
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

/** Comic runs for the search of Add New, which MangaBaka mostly does not carry. */
export function ComicResults({ query, language, showAdult }: { query: string; language: string; showAdult: boolean }) {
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
    request<{ results: ComicRun[] }>(`/api/search/comics?q=${encodeURIComponent(query)}`, { signal: controller.signal })
      .then((response) => {
        if (!controller.signal.aborted) setRuns(response.results ?? []);
      })
      .catch((caught) => {
        if (!controller.signal.aborted) setFailed(caught instanceof Error ? caught.message : String(caught));
      });
    return () => {
      controller.abort();
      visit.current += 1;
    };
  }, [query]);

  const add = async (run: ComicRun) => {
    setAdding(run.id);
    const started = visit.current;
    let follow = run.numbered_from_one && !run.shares_title;
    try {
      const work = {
        title: run.title,
        year: run.year ?? undefined,
        work_type: "Comic",
        original_language: "en",
        language,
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
  if (runs.length === 0) return null;
  const shown = showAdult ? runs : runs.filter((run) => !run.content_rating);
  const hidden = runs.length - shown.length;
  return (
    <section>
      <h2>{t("Comics")}</h2>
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
              {run.library_manga_id ? (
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
      <p className="muted small">
        {t("Comic data: Comic Vine.")}
        {showAdult ? null : <> {t("Comic Vine has no age ratings: only comics whose description or publisher says so are hidden as adult.")}</>}
      </p>
    </section>
  );
}
