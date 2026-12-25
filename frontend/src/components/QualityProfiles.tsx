import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Icon, useApp } from "../components";
import { msg, t, tn } from "../i18n";
import type { QualityProfile, QualityProfileInput, SourceKind } from "../types";
import { LoadError } from "./LoadError";

const KINDS: Record<SourceKind, string> = {
  usenet: msg("Usenet"),
  torrent: msg("Torrents"),
  direct: msg("Direct downloads (public libraries)"),
  official: msg("Official platforms"),
  origin: msg("Original scanlation groups"),
  scan_hq: msg("Scanlation catalogues"),
  aggregator: msg("Aggregators"),
  unknown: msg("Unclassified sources"),
};
const ALL_KINDS = Object.keys(KINDS) as SourceKind[];

type Tier = "permanent" | "temporary" | "off";
type Draft = { id: number | null; name: string; sources: { kind: SourceKind; tier: Tier }[]; terms: string; upgrades: boolean; cutoff: string };

function draftOf(profile: QualityProfile | null): Draft {
  const listed = profile?.sources ?? ALL_KINDS.map((kind) => ({ kind, temporary: false }));
  const missing = ALL_KINDS.filter((kind) => !listed.some((source) => source.kind === kind));
  return {
    id: profile?.id ?? null,
    name: profile?.name ?? "",
    sources: [
      ...listed.map(({ kind, temporary }) => ({ kind, tier: (temporary ? "temporary" : "permanent") as Tier })),
      ...missing.map((kind) => ({ kind, tier: "off" as Tier })),
    ],
    terms: (profile?.terms ?? []).map((item) => `${item.term} = ${item.score}`).join("\n"),
    upgrades: profile?.upgrades ?? false,
    cutoff: String(profile?.cutoff ?? 0),
  };
}

/** One "words = score" per line; null when a line is not that. */
export function parseTerms(text: string): QualityProfileInput["terms"] | null {
  const terms: QualityProfileInput["terms"] = [];
  for (const line of text.split("\n")) {
    if (!line.trim()) continue;
    const match = /^(.*\S)\s*=\s*([+-]?\d{1,4})\s*$/.exec(line.trim());
    if (!match || Math.abs(Number(match[2])) > 1000) return null;
    terms.push({ term: match[1], score: Number(match[2]) });
  }
  return terms;
}

/** Which sources a series may use, best first. Series choose one in Edit. */
export default function QualityProfiles() {
  const { notify } = useApp();
  const [profiles, setProfiles] = useState<QualityProfile[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    try {
      setProfiles(await api.qualityProfiles());
      setError(null);
    } catch (caught) {
      setError(String(caught));
    }
  }, []);
  useEffect(() => {
    void refresh();
  }, [refresh]);

  const run = async (action: () => Promise<unknown>, success: string) => {
    setBusy(true);
    try {
      await action();
      notify("success", success);
      setDraft(null);
      await refresh();
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  const save = (current: Draft) => {
    const terms = parseTerms(current.terms);
    const sources = current.sources
      .filter((source) => source.tier !== "off")
      .map(({ kind, tier }) => ({ kind, temporary: tier === "temporary" }));
    const cutoff = Number(current.cutoff);
    if (!current.name.trim() || !sources.length || terms === null || !Number.isInteger(cutoff)) {
      notify("error", t("A profile needs a name, one allowed source, a whole number as cutoff, and terms written as: words = score."));
      return;
    }
    void run(
      () => api.saveQualityProfile({ name: current.name.trim(), sources, terms, upgrades: current.upgrades, cutoff }, current.id),
      t("Quality profile saved."),
    );
  };

  const setSource = (index: number, tier: Tier) =>
    setDraft((current) => current && {
      ...current,
      sources: current.sources.map((source, position) => (position === index ? { ...source, tier } : source)),
    });
  const moveUp = (index: number) =>
    setDraft((current) => {
      if (!current) return current;
      const sources = [...current.sources];
      [sources[index - 1], sources[index]] = [sources[index], sources[index - 1]];
      return { ...current, sources };
    });

  return (
    <section className="panel settings-section" aria-label={t("Quality profiles")}>
      <h2>{t("Quality profiles")}</h2>
      <p className="muted">{t("A profile says which sources a series may use, best first, and which words in a release name are better. Choose it under Edit on the series page. Series without a profile follow the general settings.")}</p>
      {error ? <LoadError message={error} retryLabel={t("Retry")} retry={() => void refresh()} hasData={profiles.length > 0} /> : null}
      <ul className="alert-list">
        {profiles.map((profile) => (
          <li key={profile.id} className="alert-row">
            <div>
              <strong>{profile.name}</strong>
              <div className="muted small">
                {profile.sources.map((source) => (source.temporary ? t("{source} (temporary)", { source: t(KINDS[source.kind]) }) : t(KINDS[source.kind]))).join(" · ")}
                {" · "}
                {tn(profile.series_count, "{count} series", "{count} series")}
              </div>
            </div>
            <button type="button" className="btn btn-small" disabled={busy} aria-label={t("Edit {title}", { title: profile.name })} onClick={() => setDraft(draftOf(profile))}>
              <Icon name="edit" /> {t("Edit")}
            </button>
            <button type="button" className="btn btn-small" disabled={busy} aria-label={t("Delete {name}", { name: profile.name })} onClick={() => {
              if (window.confirm(t("Delete this quality profile? Its series follow the general settings again."))) {
                void run(() => api.deleteQualityProfile(profile.id), t("Quality profile deleted."));
              }
            }}>
              <Icon name="trash" /> {t("Delete")}
            </button>
          </li>
        ))}
      </ul>
      {draft ? (
        <div className="panel">
          <div className="form-row">
            <label htmlFor="quality-profile-name">{t("Name")}</label>
            <input id="quality-profile-name" className="input" maxLength={80} value={draft.name} disabled={busy}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })} />
          </div>
          <div className="form-row">
            <p className="muted small">{t("Permanent sources are good enough to keep and always come first. Temporary ones are taken when nothing better is offered.")}</p>
            <ol className="alert-list">
              {draft.sources.map((source, index) => (
                <li key={source.kind} className="alert-row">
                  <span>{t(KINDS[source.kind])}</span>
                  <select className="input" aria-label={t(KINDS[source.kind])} value={source.tier} disabled={busy}
                    onChange={(event) => setSource(index, event.target.value as Tier)}>
                    <option value="permanent">{t("Permanent")}</option>
                    <option value="temporary">{t("Temporary")}</option>
                    <option value="off">{t("Not allowed")}</option>
                  </select>
                  <button type="button" className="btn btn-small" disabled={busy || index === 0} aria-label={t("Move {name} up", { name: t(KINDS[source.kind]) })} onClick={() => moveUp(index)}>
                    {t("Up")}
                  </button>
                </li>
              ))}
            </ol>
          </div>
          <div className="form-row">
            <label htmlFor="quality-profile-terms">{t("Scored terms")}</label>
            <textarea id="quality-profile-terms" className="input" rows={4} value={draft.terms} disabled={busy}
              placeholder={"digital = 10\nlow quality = -20"}
              onChange={(event) => setDraft({ ...draft, terms: event.target.value })} />
            <p className="muted small">{t("One per line: words = score. Words are matched in indexer release names; the higher total is preferred within one source.")}</p>
          </div>
          <div className="form-row">
            <label className="checkbox-row">
              <input type="checkbox" checked={draft.upgrades} disabled={busy}
                onChange={(event) => setDraft({ ...draft, upgrades: event.target.checked })} />{" "}
              {t("Replace files with better releases")}
            </label>
            <p className="muted small">{t("Off by default. Releases come from the indexers' feed and the source pages, without extra searches. The old file goes to the recycle bin only when the new one is imported.")}</p>
          </div>
          {draft.upgrades ? (
            <div className="form-row">
              <label htmlFor="quality-profile-cutoff">{t("Cutoff score")}</label>
              <input id="quality-profile-cutoff" className="input" type="number" step={1} value={draft.cutoff} disabled={busy}
                onChange={(event) => setDraft({ ...draft, cutoff: event.target.value })} />
              <p className="muted small">{t("A file from a permanent source with at least this term score is kept for good.")}</p>
            </div>
          ) : null}
          <button type="button" className="btn btn-primary" disabled={busy} onClick={() => save(draft)}>
            <Icon name="check" /> {t("Save profile")}
          </button>{" "}
          <button type="button" className="btn" disabled={busy} onClick={() => setDraft(null)}>{t("Cancel")}</button>
        </div>
      ) : (
        <button type="button" className="btn" onClick={() => setDraft(draftOf(null))}>
          {t("New quality profile")}
        </button>
      )}
    </section>
  );
}
