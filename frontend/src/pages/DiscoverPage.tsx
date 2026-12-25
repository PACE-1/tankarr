import { type ReactNode, useEffect, useId, useState } from "react";
import { EmptyState, Spinner, useApp } from "../components";
import { ListState, TitleStrip, useAddTitle, useDiscoverRow } from "../components/DiscoverTitles";
import { useRequestOptions } from "../components/RequestDialog";
import type { DiscoverTitle } from "../types";
import { msg, t } from "../i18n";

/** The genres of `GENRES` in tankarr/discovery.py. */
const GENRES: Record<string, string> = {
  action: msg("Action"),
  adventure: msg("Adventure"),
  comedy: msg("Comedy"),
  drama: msg("Drama"),
  ecchi: msg("Ecchi"),
  fantasy: msg("Fantasy"),
  horror: msg("Horror"),
  mahou_shoujo: msg("Mahou Shoujo"),
  mecha: msg("Mecha"),
  music: msg("Music"),
  mystery: msg("Mystery"),
  psychological: msg("Psychological"),
  romance: msg("Romance"),
  "sci-fi": msg("Sci-Fi"),
  slice_of_life: msg("Slice of Life"),
  sports: msg("Sports"),
  supernatural: msg("Supernatural"),
  thriller: msg("Thriller"),
};
const TYPES: [string, string][] = [["Manga", msg("Manga")], ["Manhwa", msg("Manhwa")], ["Manhua", msg("Manhua")]];
const STATUSES: [string, string][] = [["ongoing", msg("Continuing")], ["ended", msg("Ended")], ["hiatus", msg("Hiatus")]];

type Filters = { type: string; status: string; genre: string; hideOwned: boolean };

function readFilters(search: string): Filters {
  const values = new URLSearchParams(search);
  const genre = values.get("genre") ?? "";
  return {
    type: values.get("type") ?? "",
    status: values.get("status") ?? "",
    genre: Object.hasOwn(GENRES, genre) ? genre : "action",
    hideOwned: values.get("owned") === "hide",
  };
}

function writeFilters(filters: Filters): string {
  const values = new URLSearchParams();
  if (filters.type) values.set("type", filters.type);
  if (filters.status) values.set("status", filters.status);
  if (filters.genre !== "action") values.set("genre", filters.genre);
  if (filters.hideOwned) values.set("owned", "hide");
  const search = values.toString();
  return search ? `#/discover?${search}` : "#/discover";
}

export default function DiscoverPage({ initialFilters }: { initialFilters: string }) {
  const { health } = useApp();
  const requester = useRequestOptions();
  // A failed health check clears `health`; the lists stay on the page.
  const [enabled, setEnabled] = useState<boolean | null>(null);
  useEffect(() => {
    if (requester) setEnabled(requester.discovery_enabled);
    else if (health) setEnabled(health.discovery_enabled ?? false);
  }, [health, requester]);
  if (enabled === null) return <div className="page"><Spinner /></div>;
  if (!enabled) {
    return (
      <div className="page">
        <EmptyState
          icon="discover"
          title={t("Discovery is off")}
          hint={requester ? null : <a href="#/settings?tab=metadata">{t("Turn it on under Settings, Metadata.")}</a>}
        />
      </div>
    );
  }
  return <DiscoverRows initialFilters={initialFilters} />;
}

function DiscoverRows({ initialFilters }: { initialFilters: string }) {
  const [filters, setFilters] = useState(() => readFilters(initialFilters));
  const { dialog, add, current } = useAddTitle();

  // The address keeps the filters, so Back from a title returns to the same lists.
  useEffect(() => {
    window.history.replaceState(null, "", writeFilters(filters));
  }, [filters]);

  const change = (part: Partial<Filters>) => setFilters((value) => ({ ...value, ...part }));
  const select = (works: DiscoverTitle[]) =>
    works.map(current).filter((work) =>
      (!filters.type || work.work_type === filters.type)
      && (!filters.status || work.status === filters.status)
      && !(filters.hideOwned && work.in_library));
  const row = { select, onAdd: add };

  return (
    <div className="page">
      {dialog}
      <div className="discover-filters" role="group" aria-label={t("Filter titles")}>
        <select className="input" aria-label={t("Type")} value={filters.type} onChange={(event) => change({ type: event.target.value })}>
          <option value="">{t("All types")}</option>
          {TYPES.map(([value, label]) => <option key={value} value={value}>{t(label)}</option>)}
        </select>
        <select className="input" aria-label={t("Status")} value={filters.status} onChange={(event) => change({ status: event.target.value })}>
          <option value="">{t("Any status")}</option>
          {STATUSES.map(([value, label]) => <option key={value} value={value}>{t(label)}</option>)}
        </select>
        <label className="checkbox-row">
          <input type="checkbox" checked={filters.hideOwned} onChange={(event) => change({ hideOwned: event.target.checked })} />
          {t("Hide titles in the library")}
        </label>
      </div>
      <DiscoverRow row="trending" title={t("Trending")} {...row} />
      <DiscoverRow row="popular" title={t("Popular")} {...row} />
      <DiscoverRow row="upcoming" title={t("Upcoming")} hint={t("Volumes on sale within 30 days, then announced titles.")} {...row} />
      <DiscoverRow
        row={`genres/${filters.genre}`}
        title={t("By genre")}
        control={
          <select className="input" aria-label={t("Genre")} value={filters.genre} onChange={(event) => change({ genre: event.target.value })}>
            {Object.entries(GENRES).map(([value, label]) => <option key={value} value={value}>{t(label)}</option>)}
          </select>
        }
        {...row}
      />
      <p className="muted small">
        {t("Lists from")}{" "}
        <a href="https://mangabaka.org" target="_blank" rel="noreferrer">MangaBaka</a>{" · "}
        <a href="https://anilist.co" target="_blank" rel="noreferrer">AniList</a>
      </p>
    </div>
  );
}

function DiscoverRow({ row, title, hint, control, select, onAdd }: {
  row: string;
  title: string;
  hint?: string;
  control?: ReactNode;
  select: (works: DiscoverTitle[]) => DiscoverTitle[];
  onAdd: (work: DiscoverTitle) => void;
}) {
  const heading = useId();
  const { list, error, retry } = useDiscoverRow(row);
  const works = select(list?.results ?? []);
  const empty = works.length ? null : list?.results.length ? t("No titles match the filters.") : t("No titles to show.");
  return (
    <section className="discover-row" aria-labelledby={heading}>
      <div className="discover-row-heading">
        <h2 id={heading}>{title}</h2>
        {control}
        {hint ? <span className="muted small">{hint}</span> : null}
      </div>
      <ListState list={list} error={error} retry={retry} empty={empty} />
      {works.length ? <TitleStrip key={row} works={works} onAdd={onAdd} label={title} /> : null}
    </section>
  );
}
