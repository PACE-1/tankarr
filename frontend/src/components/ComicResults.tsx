import { useEffect, useState } from "react";
import { request } from "../api";
import { Cover, Icon, navigate, Spinner, StatusPill, useAppActions } from "../components";
import { t, tn } from "../i18n";
import type { Manga } from "../types";

export type ComicRun = {
  id: string;
  title: string;
  year: number | null;
  publisher: string | null;
  issue_count: number;
  description: string;
  cover_url: string | null;
  numbered_from_one: boolean;
  library_manga_id: string | null;
};

const SHOWN = 6;

/** Comic runs for the search of Add New, which MangaBaka mostly does not carry. */
export function ComicResults({ query, language }: { query: string; language: string }) {
  const { notify } = useAppActions();
  const [runs, setRuns] = useState<ComicRun[] | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [all, setAll] = useState(false);
  const [adding, setAdding] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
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
    return () => controller.abort();
  }, [query]);

  const add = async (run: ComicRun) => {
    setAdding(run.id);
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
        // Other numbering would want issues that do not exist: want none yet.
        monitor_mode: run.numbered_from_one ? "all" : "none",
      };
      const added = await request<Manga>("/api/manga/manual", { method: "POST", body: JSON.stringify(work) });
      notify("success", t("{title} added.", { title: added.title }));
      if (!run.numbered_from_one) notify("error", t("The issues of this run are not numbered from 1. Nothing is downloaded until you choose."));
      // Covers and issue details come with the Comic Vine identity.
      await request(`/api/manga/${encodeURIComponent(added.id)}/metadata/correlations`, {
        method: "PUT",
        body: JSON.stringify({ correlations: { comicvine: run.id } }),
      }).catch((caught) => {
        notify("error", caught instanceof Error ? caught.message : String(caught));
      });
      // Every issue is Wanted now. Look for them at once, without holding the page.
      // Every issue is Wanted now. Look for them at once, without holding the page.
      if (run.numbered_from_one) void request(`/api/manga/${encodeURIComponent(added.id)}/search`, { method: "POST" }).catch((caught) => {
        notify("error", caught instanceof Error ? caught.message : String(caught));
      });
      navigate(`/series/${encodeURIComponent(added.id)}`);
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
      setAdding(null);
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
  return (
    <section>
      <h2>{t("Comics")}</h2>
      <div className="result-list">
        {(all ? runs : runs.slice(0, SHOWN)).map((run) => (
          <div key={run.id} className={`result-card ${run.library_manga_id ? "result-card-existing" : ""}`}>
            <Cover url={run.cover_url} title={run.title} className="result-cover" />
            <div className="result-body">
              <div className="result-title-row">
                <h3>{run.title}</h3>
                <StatusPill kind="muted">{t("Comic")}</StatusPill>
              </div>
              <div className="muted small">
                {[run.publisher, tn(run.issue_count, "{count} issue", "{count} issues")].filter(Boolean).join(" · ")}
              </div>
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
      {!all && runs.length > SHOWN ? (
        <button type="button" className="btn" onClick={() => setAll(true)}>{t("Show all")}</button>
      ) : null}
      <p className="muted small">{t("Comic data: Comic Vine.")}</p>
    </section>
  );
}
