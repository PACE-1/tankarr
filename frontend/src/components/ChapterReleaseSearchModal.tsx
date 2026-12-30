import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import type {
  Chapter,
  ChapterReleaseSearchResponse,
  TorrentRelease,
} from "../types";
import {
  Icon,
  Modal,
  Spinner,
  StatusPill,
  availabilityLabel,
  chapterLabel,
  formatDate,
  humanize,
  useApp,
} from "../components";
import { locale, t } from "../i18n";
import { tu, type SlotUnit } from "../slotUnit";
import { grabNotice } from "../grabNotice";
import { confirmRejected, isRejected as rejected, refusedSource } from "../rejectedGrab";
import { DiscardedResults } from "./DiscardedResults";
import { ReleaseVerdict } from "./ReleaseVerdict";
import { SlotHistory } from "./SlotHistory";

type SeriesTarget = {
  id: string;
  title: string;
  preferred_language: string;
  /** Numbered by issue, not by chapter. */
  unit?: SlotUnit;
};

export type ChapterSearchTarget = {
  key: string;
  chapter: string | null;
  volume: string | null;
};

function comparableNumber(value: string | null): string {
  if (!value) return "";
  const numeric = Number(value);
  return Number.isFinite(numeric) ? String(numeric) : value.trim().toLocaleLowerCase();
}

function rangeContains(hint: string | null, wanted: string | null): boolean {
  if (!hint || !wanted) return false;
  const target = Number(wanted);
  const match = hint.match(/^\s*(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)\s*$/);
  if (Number.isFinite(target) && match) {
    return target >= Number(match[1]) && target <= Number(match[2]);
  }
  return comparableNumber(hint) === comparableNumber(wanted);
}

function torrentMatch(
  release: TorrentRelease,
  target: ChapterSearchTarget,
): "chapter" | "volume" | null {
  if (target.chapter && rangeContains(release.chapter, target.chapter)) return "chapter";
  if (target.volume && rangeContains(release.volume, target.volume)) return "volume";
  return null;
}

export function ChapterReleaseSearchModal({
  manga,
  target,
  onClose,
  onQueued,
}: {
  manga: SeriesTarget;
  target: ChapterSearchTarget;
  onClose: () => void;
  onQueued: () => Promise<void>;
}) {
  const { notify } = useApp();
  const unit = manga.unit ?? "chapter";
  const [result, setResult] = useState<ChapterReleaseSearchResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [queuedIds, setQueuedIds] = useState<Set<string>>(new Set());

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    void api.searchChapterReleases(manga.id, target.chapter, target.volume)
      .then((response) => {
        if (active) setResult(response);
      })
      .catch((caught) => {
        if (active) setError(String(caught));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [manga.id, target.chapter, target.volume]);

  const directReleases = useMemo(
    () =>
      [...(result?.direct_releases ?? [])].sort(
        (left, right) =>
          Number(right.downloaded) - Number(left.downloaded) ||
          (right.version ?? 1) - (left.version ?? 1) ||
          (right.pages ?? 0) - (left.pages ?? 0),
      ),
    [result],
  );
  const torrentReleases = useMemo(
    () =>
      [...(result?.torrent.results ?? [])].sort(
        (left, right) =>
          // The number alone can be that of a spin-off or of another run.
          Number(Boolean(right.decision?.accepted)) - Number(Boolean(left.decision?.accepted)) ||
          Number(Boolean(torrentMatch(right, target))) -
            Number(Boolean(torrentMatch(left, target))) ||
          right.match_score - left.match_score ||
          right.seeders - left.seeders,
      ),
    [result, target],
  );

  const slotDownloaded = directReleases.some((release) => release.downloaded);

  const queueDirect = async (release: Chapter, replace = false) => {
    const refused = refusedSource(release, chapterLabel(release.volume, release.chapter, unit));
    const question = replace
      ? t("Replace the file already in the library for {chapter} with this release from {source}? The current file is kept until the replacement is verified and imported.", {
          chapter: chapterLabel(release.volume, release.chapter, unit),
          source: release.source_name || release.provider,
        })
      : refused ? t("Grab it anyway?") : "";
    if (question && !window.confirm([refused, question].filter(Boolean).join(" "))) return;
    setBusy(true);
    try {
      await api.download(release.id, replace);
      setQueuedIds((current) => new Set(current).add(release.id));
      notify(
        "success",
        t("{chapter} queued from {source}.", { chapter: chapterLabel(release.volume, release.chapter, unit), source: release.provider }),
      );
      await onQueued();
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  // A release of something else, a pack for instance, leaves the owned file alone.
  const fills = (release: TorrentRelease) =>
    Boolean(release.decision?.accepted) ||
    (target.chapter
      ? comparableNumber(release.chapter) === comparableNumber(target.chapter)
      : !release.chapter && comparableNumber(release.volume) === comparableNumber(target.volume));

  const grabTorrent = async (release: TorrentRelease) => {
    const filling = fills(release);
    if (filling && result?.owned) {
      const named = {
        chapter: chapterLabel(target.volume, target.chapter, unit),
        title: release.title,
        source: release.provider_label,
      };
      const question = rejected(release)
        ? t("“{title}” from {source} is rejected by the automatic rules: {reason}. It can be a different work. Replace the file already in the library for {chapter} with it anyway? The current file is kept until the replacement is verified and imported.", { ...named, reason: release.decision?.reasons.join(" · ") })
        : t("Replace the file already in the library for {chapter} with “{title}” from {source}? The current file is kept until the replacement is verified and imported.", named);
      if (!window.confirm(question)) return;
    } else if (!confirmRejected({ ...release, source: release.provider_label })) return;
    setBusy(true);
    try {
      const job = await api.grabTorrent(manga.id, release.provider, release.id, filling
        ? { chapter: target.chapter, volume: target.chapter ? null : target.volume }
        : undefined, rejected(release));
      setQueuedIds((current) =>
        new Set(current).add(`${release.provider}:${release.id}`),
      );
      notify("success", grabNotice(release.title, job));
      await onQueued();
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal keepsInput={false}
      wide
      title={t("Interactive Search · {title} · {chapter}", { title: manga.title, chapter: chapterLabel(target.volume, target.chapter, unit) })}
      onClose={onClose}
      footer={<button type="button" className="btn" onClick={onClose}>{t("Close")}</button>}
    >
      <div className="search-scope manual-search-scope">
        <StatusPill kind="provider">
          {target.volume && !target.chapter ? t("Exact volume") : tu(unit, "Exact chapter")}
        </StatusPill>
        <span className="muted small">{t("Direct providers and Prowlarr indexers")}</span>
      </div>
      {loading ? <Spinner /> : null}
      {error ? <div className="banner banner-warn"><Icon name="alert" /> {error}</div> : null}
      {!loading && result ? (
        <div className="manual-release-sections">
          <section>
            <h3>{t("Direct providers")}</h3>
            <div className="source-search-summary">
              {result.direct_sources.map((source, index) => (
                <span
                  className="small"
                  key={`${source.provider}:${source.provider_manga_id ?? index}:${source.state}`}
                  title={source.error ?? source.reason}
                >
                  <StatusPill
                    kind={
                      source.state === "matched"
                        ? "success"
                        : source.state === "error"
                          ? "warn"
                          : "muted"
                    }
                  >
                    {source.label} · {humanize(source.state)}
                  </StatusPill>
                </span>
              ))}
            </div>
            {directReleases.length ? (
              <div className="manual-release-list">
                {directReleases.map((release) => (
                  <article className="manual-release-row manual-release-row-direct" key={release.id}>
                    <div className="manual-release-identity">
                      <StatusPill kind="provider">{release.source_name || humanize(release.provider)}</StatusPill>
                    </div>
                    <div className="manual-release-details muted small">
                      {release.source_chapter &&
                      comparableNumber(release.source_chapter) !==
                        comparableNumber(release.chapter) ? (
                        <span>
                          {t("Canonical {chapter} · source item {source}", { chapter: release.chapter, source: release.source_chapter })}
                        </span>
                      ) : null}
                      {release.selection ? <div className="manual-release-selection muted small" aria-label={t("Automatic selection")}>
                        {release.selection.selected ? t("Automatic choice:") : t("Not selected:")} {release.selection.reasons.join(" · ")}
                        {release.selection.next_retry_at ? " · " + t("Retry after {time}", { time: new Date(release.selection.next_retry_at * 1000).toLocaleTimeString(locale()) }) : ""}
                      </div> : null}
                      <span>v{release.version ?? 1}</span>
                      <span>{release.publish_at ? formatDate(release.publish_at) : t("Unknown date")}</span>
                    </div>
                    <div className="manual-release-actions">
                        {release.source_url ? (
                          <a className="btn btn-ghost btn-small" href={release.source_url} target="_blank" rel="noreferrer">
                            <Icon name="external" size={13} /> {t("Source")}
                          </a>
                        ) : null}
                        <button
                          type="button"
                          className={`btn btn-small ${slotDownloaded && !release.downloaded ? "" : "btn-primary"}`}
                          disabled={busy || release.downloaded || queuedIds.has(release.id) || Boolean(release.queue_status)}
                          onClick={() => void queueDirect(release, slotDownloaded && !release.downloaded)}
                          title={
                            slotDownloaded && !release.downloaded
                              ? tu(unit, "Delete the current file for this chapter and download this release instead")
                              : undefined
                          }
                        >
                          <Icon name={slotDownloaded && !release.downloaded ? "refresh" : "download"} size={13} />
                          {release.downloaded
                            ? t("In library")
                            : release.queue_status || queuedIds.has(release.id)
                              ? t("Queued")
                              : slotDownloaded
                                ? t("Replace file")
                                : t("Grab")}
                        </button>
                    </div>
                  </article>
                ))}
              </div>
            ) : <p className="muted small">{tu(unit, "No verified direct release exposes this chapter yet.")}</p>}
          </section>
          <section>
            <h3>{t("Indexers")}</h3>
            {result.torrent.errors.map((item) => (
              <div className="banner banner-warn" key={`${item.provider}:${item.error}`}>
                <Icon name="alert" /> {item.provider}: {item.error}
              </div>
            ))}
            {manga.preferred_language !== "en" ? (
              <p className="muted small">{t("Importing indexer releases requires English for OCR verification.")}</p>
            ) : torrentReleases.length ? (
              <div className="manual-release-list">
                {torrentReleases.map((release) => {
                  const match = torrentMatch(release, target);
                  const key = `${release.provider}:${release.id}`;
                  const replaces = Boolean(result.owned) && fills(release);
                  const fixed = replaces && !result.replaceable;
                  return (
                    <article className="manual-release-row" key={key}>
                      <div className="manual-release-identity manual-release-identity-stacked">
                        <StatusPill kind="provider">{release.provider_label}</StatusPill>
                        {release.source_url ? (
                          <a className="table-link manual-release-title" href={release.source_url} target="_blank" rel="noreferrer">
                            {release.title}
                          </a>
                        ) : <div className="manual-release-title">{release.title}</div>}
                        <div className="muted small">{release.size} · {availabilityLabel(release)}</div>
                      </div>
                      <div className="manual-release-details">
                        <StatusPill kind={match && !rejected(release) ? "success" : "muted"}>
                          {match && rejected(release) ? t("Same number") : match === "chapter" ? tu(unit, "Chapter match") : match === "volume" ? t("Volume match") : t("Series result")}
                        </StatusPill>
                        {/* The share of the searched words in the name: a spin-off has them all. */}
                        {rejected(release) ? null : <span className="muted small">{t("{percent}% match", { percent: release.match_score })}</span>}
                        <ReleaseVerdict decision={release.decision} />
                      </div>
                      <div className="manual-release-actions">
                            <button
                              type="button"
                              className={`btn btn-small ${replaces ? "" : "btn-primary"}`}
                              disabled={busy || fixed || Boolean(release.download) || queuedIds.has(key)}
                              title={fixed ? t("The file in the library did not come from an indexer release, so a download cannot replace it. Delete the file first.") : undefined}
                              onClick={() => void grabTorrent(release)}
                            >
                              <Icon name={replaces ? "refresh" : "download"} size={13} />
                              {release.download || queuedIds.has(key) ? t("Queued") : replaces ? t("Replace file") : t("Grab")}
                            </button>
                      </div>
                    </article>
                  );
                })}
              </div>
            ) : <p className="muted small">{t("No indexer result found for “{query}”.", { query: result.torrent.query })}</p>}
            <DiscardedResults discarded={result.torrent.discarded} />
          </section>
          <section>
            <h3>{t("History")}</h3>
            <SlotHistory mangaId={manga.id} chapter={target.chapter} volume={target.volume} />
          </section>
        </div>
      ) : null}
    </Modal>
  );
}
