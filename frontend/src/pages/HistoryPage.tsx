import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import ReleaseBlocklist from "../components/ReleaseBlocklist";
import { SeriesFilter } from "../components/SeriesFilter";
import { LoadError } from "../components/LoadError";
import ImportDecisionsDetails from "../components/ImportDecisionsDetails";
import {
  Cover,
  EmptyState,
  Icon,
  Pagination,
  Spinner,
  StatusPill,
  chapterLabel,
  formatDate,
  jobStatusPill,
  providerChainLabel,
  seriesPath,
  useApp,
} from "../components";
import type { HistoryPayload, HistoryQuery, Job, TorrentDownload } from "../types";
import { t, tn } from "../i18n";
import { jobSlotUnit, tu } from "../slotUnit";

type HistoryRow = Pick<Job, "id" | "manga_id" | "manga_title" | "manga_is_comic" | "manga_is_collected" | "manga_cover_url" | "chapter_volume" | "chapter_number" | "chapter_title" | "chapter_provider" | "chapter_source_name" | "status" | "message" | "result_path" | "updated_at"> & {
  key: string;
  torrent?: TorrentDownload;
};

function torrentHistoryRow(torrent: TorrentDownload): HistoryRow {
  return {
    key: `torrent:${torrent.id}`, id: torrent.id, torrent,
    manga_id: torrent.manga_id, manga_title: torrent.manga_title, manga_is_comic: torrent.manga_is_comic, manga_is_collected: torrent.manga_is_collected, manga_cover_url: torrent.manga_cover_url,
    chapter_volume: torrent.volume_hint, chapter_number: torrent.chapter_hint, chapter_title: torrent.title,
    chapter_provider: torrent.source, chapter_source_name: torrent.indexer,
    status: torrent.status === "imported" ? "completed" : "failed", message: torrent.message,
    result_path: null, updated_at: torrent.updated_at,
  };
}

type HistoryStateFilter = "all" | "completed" | "failed";
type HistorySort = HistoryQuery["sort"];
type SortDirection = "asc" | "desc";
const PAGE_SIZE = 20;
const NO_SERIES: string[] = [];

export default function HistoryPage() {
  const { notify, refreshJobs } = useApp();
  const [history, setHistory] = useState<HistoryPayload | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const pending = useRef<AbortController | null>(null);
  const [filter, setFilter] = useState("");
  const [query, setQuery] = useState("");
  const [stateFilter, setStateFilter] = useState<HistoryStateFilter>("all");
  const [sort, setSort] = useState<HistorySort>("updated");
  const [sortDirection, setSortDirection] = useState<SortDirection>("desc");
  const [page, setPage] = useState(1);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    setLoadError(null);
    try {
      const next = await api.history({
        state: stateFilter === "all" ? undefined : stateFilter,
        q: query, sort, descending: sortDirection === "desc",
        limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE,
      }, controller.signal);
      if (controller.signal.aborted) return;
      setHistory(next);
      // Removing or retrying the last row of a page can empty it.
      setPage((current) => Math.min(current, Math.max(1, Math.ceil(next.total / PAGE_SIZE))));
    } catch (caught) {
      if (!controller.signal.aborted) setLoadError(t("History unavailable: {error}", { error: String(caught) }));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, [page, query, sort, sortDirection, stateFilter]);
  // A retry finishes with the filters and page shown then, not those it started with.
  const reload = useRef(load);
  reload.current = load;

  useEffect(() => {
    void load();
    return () => pending.current?.abort();
  }, [load]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setQuery(filter.trim());
      setPage(1);
    }, 250);
    return () => window.clearTimeout(timer);
  }, [filter]);

  const stateCounts = history?.counts ?? { completed: 0, failed: 0 };
  const total = stateCounts.completed + stateCounts.failed;
  const rows = useMemo<HistoryRow[]>(
    () => (history?.records ?? []).map((record) => record.kind === "job"
      ? { ...record.job, key: `job:${record.job.id}` }
      : torrentHistoryRow(record.torrent)),
    [history],
  );

  const changeSort = (nextSort: HistorySort) => {
    setSort(nextSort);
    setSortDirection(nextSort === "updated" ? "desc" : "asc");
    setPage(1);
  };
  const historyControls = (
    <HistoryControls
      filter={filter}
      series={history?.series ?? NO_SERIES}
      onFilterChange={setFilter}
      stateFilter={stateFilter}
      stateCounts={stateCounts}
      onStateFilterChange={(next) => { setStateFilter(next); setPage(1); }}
      sort={sort}
      sortDirection={sortDirection}
      onSortChange={changeSort}
      onSortDirectionChange={() => { setSortDirection((current) => current === "asc" ? "desc" : "asc"); setPage(1); }}
      total={total}
      filteredTotal={history?.total ?? 0}
    />
  );

  const retry = async (row: HistoryRow, overrideQuality = false) => {
    setBusy(true);
    try {
      if (row.torrent) await api.retryTorrent(row.id);
      else await api.retryJob(row.id, { overrideQuality });
      notify("success", row.torrent ? t("Release requeued.") : overrideQuality ? t("Job requeued; the length gate is waived for it.") : t("Job requeued."));
      await Promise.all([reload.current(), refreshJobs()]);
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  const confirmLanguage = async (row: HistoryRow) => {
    setBusy(true);
    try {
      const updated = await api.importTorrent(row.id, { confirmLanguage: true });
      notify(
        updated.status === "imported" ? "success" : "error",
        updated.status === "imported" ? t("Release imported.") : updated.message,
      );
      await Promise.all([reload.current(), refreshJobs()]);
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  const removeJob = async (jobId: number) => {
    setBusy(true);
    try {
      await api.deleteJob(jobId);
      await reload.current();
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="page">
      <div className="toolbar activity-toolbar">
        <div>
          <h1 className="page-title">{t("Activity")}</h1>
          <nav className="page-tabs" aria-label={t("Activity sections")}>
            <a className="page-tab" href="#/activity">
              {t("Queue")}
            </a>
            <a className="page-tab active" href="#/history" aria-current="page">
              {t("History")}
            </a>
          </nav>
        </div>
      </div>
      {loadError ? <LoadError message={loadError} retryLabel={t("Retry history")} retry={() => void load()} loading={loading} hasData={total > 0} /> : null}
      {history === null ? (
        // A failed first load shows its error with Retry, not a spinner.
        loadError ? null : <Spinner />
      ) : total === 0 ? (
        loadError ? null : <EmptyState icon="history" title={t("No history yet")} />
      ) : history.total === 0 ? (
        <>
          {historyControls}
          <EmptyState icon="search" title={t("No history records match these filters")} />
        </>
      ) : (
        <>
        {historyControls}
        <div className="data-table-frame">
        <table className="table responsive-list-table history-table">
          <thead>
            <tr>
              <th className="col-cover" aria-label={t("Cover")} />
              <th>{t("Series")}</th>
              <th>{t("Item")}</th>
              <th className="col-provider">{t("Provider")}</th>
              <th className="col-status">{t("Status")}</th>
              <th>{t("Detail")}</th>
              <th className="col-date">{t("Updated")}</th>
              <th className="col-actions" aria-label={t("Actions")} />
            </tr>
          </thead>
          <tbody>
            {rows.map((job) => {
              const pill = jobStatusPill(job.status);
              return (
                <tr key={job.key}>
                  <td className="col-cover" data-label={t("Cover")}>
                    <Cover url={job.manga_cover_url} title={job.manga_title ?? "?"} className="table-cover" />
                  </td>
                  <td className="history-series" data-label={t("Series")}>
                    <a className="table-link" href={seriesPath(job.manga_id)}>
                      {job.manga_title ?? job.manga_id}
                    </a>
                  </td>
                  <td className="history-item" data-label={t("Item")}>{chapterLabel(job.chapter_volume, job.chapter_number, jobSlotUnit(job))}{job.torrent ? <div className="muted small">{job.torrent.title}</div> : null}</td>
                  <td className="col-provider" data-label={t("Source")}>
                    <StatusPill kind="provider">
                      {providerChainLabel(job.chapter_provider ?? "unknown", job.chapter_source_name)}
                    </StatusPill>
                  </td>
                  <td className="col-status" data-label={t("Status")}>
                    {!job.torrent && job.status === "failed" && (job.message ?? "").startsWith("DegradedPagesError") ? (
                      <StatusPill kind="muted">
                        <span title={t("Tankarr refused this download because the pages were unreadable (strips or fragments); the failover moves on to another source.")}>
                          {t("Refused · unreadable")}
                        </span>
                      </StatusPill>
                    ) : (
                      <StatusPill kind={pill.kind}>{pill.label}</StatusPill>
                    )}
                  </td>
                  <td className="muted history-message" data-label={t("Detail")} title={job.message}>
                    <div>{job.status === "completed" && job.result_path ? job.result_path : job.message}</div>
                    {job.torrent ? <ImportDecisionsDetails evidence={job.torrent.language_evidence ?? {}} importedPaths={job.torrent.imported_paths} /> : null}
                  </td>
                  <td className="col-date muted" data-label={t("Updated")}>{formatDate(job.updated_at)}</td>
                  <td className="col-actions" data-label={t("Actions")}>
                    {job.torrent?.review_reason === "language" ? (
                      <button
                        type="button"
                        className="btn btn-ghost btn-icon"
                        disabled={busy}
                        title={t("Confirm the language and import")}
                        aria-label={t("Confirm the language and import")}
                        onClick={() => void confirmLanguage(job)}
                      >
                        <Icon name="library" size={15} />
                      </button>
                    ) : null}
                    {job.status === "failed" ? (
                      <button
                        type="button"
                        className="btn btn-ghost btn-icon"
                        disabled={busy}
                        title={t("Retry download")}
                        onClick={() => void retry(job)}
                      >
                        <Icon name="retry" size={15} />
                      </button>
                    ) : null}
                    {!job.torrent && job.status === "failed" &&
                    (job.message ?? "").startsWith("DegradedPagesError") &&
                    !(job.message ?? "").includes("taller than they are wide") ? (
                      <button
                        type="button"
                        className="btn btn-ghost btn-icon"
                        disabled={busy}
                        title={tu(jobSlotUnit(job), "Download anyway: accept this chapter although it is shorter than the series' usual (unreadable strips can never be accepted)")}
                        onClick={() => void retry(job, true)}
                      >
                        <Icon name="download" size={15} />
                      </button>
                    ) : null}
                    {!job.torrent ? <button
                      type="button"
                      className="btn btn-ghost btn-icon"
                      disabled={busy}
                      title={t("Remove from history")}
                      onClick={() => void removeJob(job.id)}
                    >
                      <Icon name="trash" size={15} />
                    </button> : null}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        </div>
        <Pagination
          page={page}
          pageSize={PAGE_SIZE}
          total={history.total}
          onPageChange={setPage}
          itemLabel={t("history records")}
          ariaLabel={t("History pages")}
        />
        </>
      )}
      <ReleaseBlocklist />
    </div>
  );
}

function HistoryControls({
  filter,
  series,
  onFilterChange,
  stateFilter,
  stateCounts,
  onStateFilterChange,
  sort,
  sortDirection,
  onSortChange,
  onSortDirectionChange,
  total,
  filteredTotal,
}: {
  filter: string;
  series: readonly string[];
  onFilterChange: (value: string) => void;
  stateFilter: HistoryStateFilter;
  stateCounts: Record<Exclude<HistoryStateFilter, "all">, number>;
  onStateFilterChange: (value: HistoryStateFilter) => void;
  sort: HistorySort;
  sortDirection: SortDirection;
  onSortChange: (value: HistorySort) => void;
  onSortDirectionChange: () => void;
  total: number;
  filteredTotal: number;
}) {
  return (
    <div className="list-controls" aria-label={t("Filter and sort history")}>
      <div className="list-control-fields">
        <SeriesFilter
          value={filter}
          series={series}
          onChange={onFilterChange}
          placeholder={t("Filter series or pattern…")}
          ariaLabel={t("Filter history by series or pattern")}
        />
        <select
          className="input"
          value={stateFilter}
          aria-label={t("Filter history by state")}
          onChange={(event) => onStateFilterChange(event.target.value as HistoryStateFilter)}
        >
          <option value="all">{t("State: All ({count})", { count: total })}</option>
          {stateCounts.completed ? <option value="completed">{t("State: Imported ({count})", { count: stateCounts.completed })}</option> : null}
          {stateCounts.failed ? <option value="failed">{t("State: Failed ({count})", { count: stateCounts.failed })}</option> : null}
        </select>
        <select
          className="input"
          value={sort}
          aria-label={t("Sort history")}
          onChange={(event) => onSortChange(event.target.value as HistorySort)}
        >
          <option value="updated">{t("Sort: Updated")}</option>
          <option value="series">{t("Sort: Series title")}</option>
          <option value="item">{t("Sort: Item number")}</option>
          <option value="state">{t("Sort: State")}</option>
        </select>
        <button
          type="button"
          className="btn sort-direction"
          onClick={onSortDirectionChange}
          aria-label={sortDirection === "asc" ? t("Sort descending") : t("Sort ascending")}
          title={sortDirection === "asc" ? t("Currently ascending; click to reverse") : t("Currently descending; click to reverse")}
        >
          <Icon name={sortDirection === "asc" ? "sortAscending" : "sortDescending"} />
          <span>{sortDirection === "asc" ? t("Ascending") : t("Descending")}</span>
        </button>
      </div>
      <span className="muted small list-result-count">
        {filteredTotal === total
          ? tn(total, "{count} history record", "{count} history records")
          : t("{shown} of {total} history records", { shown: filteredTotal, total })}
      </span>
    </div>
  );
}
