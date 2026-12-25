import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../api";
import {
  Cover,
  Icon,
  Spinner,
  StatusPill,
  formatDay,
  humanize,
  languageName,
} from "../components";
import { Description } from "../components/Description";
import { ListState, RatingPill, TitleAction, TitleStrip, useAddTitle, useDiscoverRow } from "../components/DiscoverTitles";
import { LoadError } from "../components/LoadError";
import { genreLabel, publisherNames, statusLabel } from "../discoverLabels";
import { discoverAddress } from "../discoverPlace";
import type { MangaSummary, TitleDetails, TitleVolume } from "../types";
import { workYears } from "../workYears";
import { msg, t, tn } from "../i18n";

const ROLES: Record<string, string> = { writer: msg("Story"), artist: msg("Art") };
const RELATIONS: Record<string, string> = {
  adaptation: msg("Adaptation"),
  alternative: msg("Alternative version"),
  parent: msg("Main story"),
  prequel: msg("Prequel"),
  sequel: msg("Sequel"),
  side_story: msg("Side story"),
  source: msg("Original work"),
  spin_off: msg("Spin-off"),
};

/** People with every role they have, in the catalogue's order. */
function credits(creators: TitleDetails["creators"]): string[] {
  const roles = new Map<string, string[]>();
  for (const { name, role } of creators) {
    roles.set(name, [...(roles.get(name) ?? []), ROLES[role] ? t(ROLES[role]) : humanize(role)]);
  }
  return [...roles].map(([name, list]) => `${name} (${list.join(", ")})`);
}

function editions(volumes: TitleVolume[]) {
  const groups = new Map<string, { label: string; volumes: TitleVolume[] }>();
  for (const volume of volumes) {
    const label = [languageName(volume.language), volume.edition, volume.publisher].filter(Boolean).join(" · ");
    const group = groups.get(label) ?? { label, volumes: [] };
    group.volumes.push(volume);
    groups.set(label, group);
  }
  return [...groups.values()];
}

export default function TitlePage({ id }: { id: string }) {
  const [title, setTitle] = useState<TitleDetails | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const { dialog, add, current } = useAddTitle();

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const value = await api.discoverTitle(id, signal);
      if (!signal?.aborted) setTitle(value);
    } catch (caught) {
      if (!signal?.aborted) setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [id]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const books = useMemo(() => editions(title?.volumes ?? []), [title]);

  if (!title) {
    return (
      <div className="page">
        <a className="muted small" href={discoverAddress()}>{t("Discover")}</a>
        {error ? <LoadError message={error} retryLabel={t("Retry")} retry={() => void load()} loading={loading} /> : <Spinner />}
      </div>
    );
  }

  const work = current(title);
  const years = workYears(work as MangaSummary);
  const people = credits(work.creators);
  const counts = [
    work.volume_count ? tn(work.volume_count, "{count} volume", "{count} volumes") : null,
    work.chapter_count
      ? tn(work.chapter_count, "{count} chapter", "{count} chapters")
      : work.latest_release_chapter
        ? t("{count} chapters so far", { count: work.latest_release_chapter })
        : null,
  ].filter(Boolean);

  return (
    <div className="page">
      {dialog}
      <a className="muted small" href={discoverAddress()}>{t("Discover")}</a>
      <div className="series-hero">
        <div className="series-hero-content">
          <Cover url={work.cover_url} title={work.title} className="series-poster" priority />
          <div className="series-info">
            <h1>
              {work.title}
              {years.label ? <span className="muted series-year" title={years.title ?? undefined}> ({years.label})</span> : null}
            </h1>
            {work.native_title ? <div className="muted">{work.native_title}</div> : null}
            <div className="chip-row">
              {work.work_type ? <StatusPill kind="muted">{work.work_type}</StatusPill> : null}
              {work.status ? <StatusPill kind="muted">{statusLabel(work.status)}</StatusPill> : null}
              {counts.map((count) => <StatusPill key={count} kind="muted">{count}</StatusPill>)}
              <RatingPill rating={work.rating} />
              {work.in_library ? <StatusPill kind="success">{t("In library")}</StatusPill> : null}
            </div>
            {people.length ? <div className="series-authors">{people.join(" · ")}</div> : null}
            {work.publishers.length ? (
              <div className="muted small series-publishers">
                {t("Published by")}{" "}
                {publisherNames(work.publishers).join(" · ")}
              </div>
            ) : null}
            {work.genres?.length ? <div className="muted small">{work.genres.map(genreLabel).join(" · ")}</div> : null}
            <div><TitleAction work={work} onAdd={add} /></div>
            {work.external_sources.length ? (
              <div className="series-external-links" aria-label={t("Linked catalogues")}>
                {work.external_sources.map((site) => (
                  <a key={site.source} href={site.url} target="_blank" rel="noreferrer">
                    {site.label}
                    {site.rating != null ? <span className="muted"> {site.rating.toFixed(1)}</span> : null}
                    <Icon name="external" size={12} />
                  </a>
                ))}
              </div>
            ) : null}
          </div>
        </div>
      </div>

      <section className="discover-row title-description">
        <h2>{t("Description")}</h2>
        {work.description ? <Description text={work.description} /> : <p className="muted">{t("No description available.")}</p>}
      </section>

      <section className="discover-row">
        <h2>{t("Volumes")}</h2>
        {work.volumes === null ? (
          <LoadError message={t("The catalogue did not answer.")} retryLabel={t("Retry")} retry={() => void load()} loading={loading} />
        ) : books.length === 0 ? (
          <p className="muted">{t("The catalogue lists no volumes in your languages.")}</p>
        ) : (
          books.map((book, index) => (
            <details key={book.label} className="title-edition" open={index === 0}>
              <summary>
                {book.label} <span className="muted">{tn(book.volumes.length, "{count} volume", "{count} volumes")}</span>
              </summary>
              <ul className="title-volumes">
                {book.volumes.map((volume) => (
                  <li key={volume.number}>
                    <span>{t("Volume {number}", { number: volume.number })}</span>
                    <span className="muted">{volume.release_date ? formatDay(volume.release_date) : t("No date")}</span>
                  </li>
                ))}
              </ul>
            </details>
          ))
        )}
      </section>

      {work.relations === null ? (
        <section className="discover-row">
          <h2>{t("Related titles")}</h2>
          <LoadError message={t("The catalogue did not answer.")} retryLabel={t("Retry")} retry={() => void load()} loading={loading} />
        </section>
      ) : work.relations.length ? (
        <section className="discover-row">
          <h2>{t("Related titles")}</h2>
          <TitleStrip
            works={work.relations.map(current)}
            onAdd={add}
            label={t("Related titles")}
            note={({ relation }) => relation && RELATIONS[relation] ? t(RELATIONS[relation]) : null}
          />
        </section>
      ) : null}

      <SimilarTitles id={title.id} current={current} onAdd={add} />
    </div>
  );
}

function SimilarTitles({ id, current, onAdd }: { id: string } & Pick<ReturnType<typeof useAddTitle>, "current"> & { onAdd: ReturnType<typeof useAddTitle>["add"] }) {
  const { list, error, retry } = useDiscoverRow(`titles/${encodeURIComponent(id)}/similar`);
  const works = (list?.results ?? []).map(current);
  return (
    <section className="discover-row">
      <h2>{t("Similar titles")}</h2>
      <ListState list={list} error={error} retry={retry} empty={works.length ? null : t("No titles to show.")} />
      {works.length ? <TitleStrip works={works} onAdd={onAdd} label={t("Similar titles")} /> : null}
    </section>
  );
}
