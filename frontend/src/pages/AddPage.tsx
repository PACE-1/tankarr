import { FormEvent, useEffect, useRef, useState } from "react";
import { api } from "../api";
import {
  Cover,
  EmptyState,
  Icon,
  LANGUAGES,
  MONITOR_OPTIONS,
  Modal,
  Pagination,
  Spinner,
  StatusPill,
  languageName,
  navigate,
  useApp,
} from "../components";
import { TitleAction } from "../components/DiscoverTitles";
import { LoadError } from "../components/LoadError";
import { RequestDialog, VolumesInput, useRequestOptions } from "../components/RequestDialog";
import { ComicResults } from "../components/ComicResults";
import { ManualSeriesDialog } from "../components/ManualSeriesDialog";
import { LibraryFolderChoice } from "../components/SeriesFolder";
import { genreLabel, statusLabel } from "../discoverLabels";
import { formatVolumes, isComicTitle, parseVolumes } from "../requestText";
import type { DiscoverTitle, MangaPreview, MangaSummary, MonitorMode, QualityProfile, RequestGroup, SeriesUnitChoice } from "../types";
import { tu } from "../slotUnit";
import { workYears } from "../workYears";
import { t, tn } from "../i18n";

const CATALOGUE = "catalogue";
const BY_HAND = "by-hand";
const RESULT_PAGE_SIZE = 20;

const ADULT_RATINGS = new Set(["erotica", "pornographic"]);

export default function AddPage({ initialQuery }: { initialQuery: string }) {
  const { health, refreshJobs } = useApp();
  const requester = useRequestOptions();
  const [query, setQuery] = useState(initialQuery);
  const [results, setResults] = useState<MangaSummary[] | null>(null);
  const [errors, setErrors] = useState<{ provider: string; error: string }[]>([]);
  const [failed, setFailed] = useState<string | null>(null);
  const [searching, setSearching] = useState(false);
  const [selected, setSelected] = useState<MangaSummary | null>(null);
  const [resultPage, setResultPage] = useState(1);
  const [byHand, setByHand] = useState(false);
  // The open dialog. An addition that ends after it was closed, or after the
  // page was left, must not take the user away from where they are.
  const dialog = useRef<string | null>(null);
  useEffect(() => {
    dialog.current = selected?.id ?? (byHand ? BY_HAND : null);
    return () => { dialog.current = null; };
  }, [selected, byHand]);
  // Off until an administrator asks, on every visit: nobody meets it by accident.
  const [showAdult, setShowAdult] = useState(false);

  const enabledLanguageCodes = health?.search_languages?.length ? health.search_languages : ["en"];
  const languageOptions = LANGUAGES.filter(([code]) => enabledLanguageCodes.includes(code));
  const configuredDefault = enabledLanguageCodes.includes(health?.default_language ?? "")
    ? health!.default_language
    : enabledLanguageCodes[0] ?? "en";
  // A pasted address names one work on purpose.
  const shown = results === null || (!requester && (showAdult || /mangabaka\.(org|dev)\//i.test(initialQuery)))
    ? results
    : results.filter((work) => !ADULT_RATINGS.has((work as { content_rating?: string | null }).content_rating ?? ""));
  const pastedId = /mangabaka\.(org|dev)\//i.test(query.trim());

  const runSearch = async (term: string) => {
    if (term.trim().length < 2) return;
    setSearching(true);
    try {
      const response = await api.search(term.trim());
      setResults(response.works ?? response.results);
      setResultPage(1);
      setErrors(response.errors);
      setFailed(null);
    } catch (caught) {
      setFailed(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setSearching(false);
    }
  };

  useEffect(() => {
    setQuery(initialQuery);
    if (initialQuery.trim().length >= 2) void runSearch(initialQuery);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialQuery]);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const term = query.trim();
    // The address keeps the search for a reload and for the way back.
    if (term === initialQuery) void runSearch(term);
    else if (term.length >= 2) navigate(`/add?q=${encodeURIComponent(term)}`);
  };

  return (
    <div className="page">
      <form className="toolbar add-search-toolbar" onSubmit={submit}>
        <div className="toolbar-group toolbar-grow">
          <input
            className="input input-grow"
            placeholder={t("Title or MangaBaka URL…")}
            aria-label={t("Search the catalogue")}
            type="search"
            enterKeyHint="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          <button type="submit" className="btn btn-primary" disabled={searching || query.trim().length < 2}>
            <Icon name="search" /> {pastedId ? t("Look up") : t("Search")}
          </button>
        </div>
      </form>

      <div className="provider-scope-note">
        <Icon name="info" size={16} />
        <span>
          {requester
            ? t("Search by title and send a request. An administrator decides about it.")
            : t("Search by title, then choose the language you want to read. Download sources are matched automatically.")}
        </span>
        {requester ? null : (
          <button type="button" className="btn" onClick={() => setByHand(true)}>
            <Icon name="add" /> {t("Add a comic by hand")}
          </button>
        )}
      </div>

      {requester ? null : (
        <label className="checkbox-row">
          <input type="checkbox" checked={showAdult} onChange={(event) => { setShowAdult(event.target.checked); setResultPage(1); }} />
          {t("Show adult content")}
        </label>
      )}

      {errors.map((item, index) => (
        <div key={`${item.provider}:${index}`} className="banner banner-warn">
          <Icon name="alert" /> {item.provider}: {item.error}
        </div>
      ))}

      {/* The search that the address holds, so typing does not ask anew. */}
      {(!requester || requester.comics) && initialQuery.trim().length >= 2 && !/mangabaka\.(org|dev)\//i.test(initialQuery) ? (
        <ComicResults query={initialQuery.trim()} language={configuredDefault} showAdult={showAdult} />
      ) : null}

      {failed !== null ? (
        <LoadError message={failed} retryLabel={t("Retry")} retry={() => void runSearch(initialQuery)} loading={searching} hasData={results !== null} />
      ) : null}
      {searching ? (
        <Spinner />
      ) : results === null && failed !== null ? null : results === null ? (
        <EmptyState
          icon="search"
          title={t("Search the catalogue")}
          hint={requester ? t("Type a title in any language.") : t("Type a title in any language. The translation language is chosen per series when you add it.")}
        />
      ) : shown === null || shown.length === 0 ? (
        <EmptyState
          icon="search"
          title={t("No works found")}
          hint={t("Try the original title, a romanized title, or paste the MangaBaka page URL.")}
        />
      ) : (
        <>
        <div className="result-list">
          {shown
            .slice((resultPage - 1) * RESULT_PAGE_SIZE, resultPage * RESULT_PAGE_SIZE)
            .map((work) => {
            const years = workYears(work);
            return (
            <div key={work.id} className={`result-card ${work.in_library ? "result-card-existing" : ""}`}>
              <Cover url={work.cover_url} title={work.title} className="result-cover" />
              <div className="result-body">
                <div className="result-title-row">
                  <h3>{work.title}</h3>
                  {years.label ? <span className="muted" title={years.title ?? undefined}>({years.label})</span> : null}
                  {work.work_type ? <StatusPill kind="muted">{work.work_type}</StatusPill> : null}
                  {work.status ? <StatusPill kind="muted">{statusLabel(work.status)}</StatusPill> : null}
                  {work.rating ? <StatusPill kind="info">{work.rating.toFixed(1)}</StatusPill> : null}
                  {work.in_library && !requester ? <StatusPill kind="muted">{t("In library")}</StatusPill> : null}
                </div>
                {work.native_title ? <div className="muted small">{work.native_title}</div> : null}
                {work.authors.length ? <div className="muted">{work.authors.join(", ")}</div> : null}
                <div className="muted small">
                  {[
                    work.volume_count ? tn(work.volume_count, "{count} volume", "{count} volumes") : null,
                    work.chapter_count
                      ? tn(work.chapter_count, "{count} chapter", "{count} chapters")
                      : work.latest_release_chapter
                        ? t("{count} chapters so far", { count: work.latest_release_chapter })
                        : null,
                    work.genres?.length ? work.genres.slice(0, 4).map(genreLabel).join(" · ") : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </div>
                <p className="result-description">{work.description || t("No description available.")}</p>
              </div>
              <div className="result-actions">
                {requester ? (
                  <TitleAction work={work as DiscoverTitle} onAdd={() => setSelected(work)} />
                ) : work.in_library ? (
                  <a className="btn" href={`#/series/${work.library_manga_id}`}>
                    <Icon name="library" /> {t("Open")}
                  </a>
                ) : (
                  <button type="button" className="btn btn-primary" onClick={() => setSelected(work)}>
                    <Icon name="add" /> {t("Add")}
                  </button>
                )}
              </div>
            </div>
            );
          })}
        </div>
        <Pagination
          page={resultPage}
          pageSize={RESULT_PAGE_SIZE}
          total={shown.length}
          onPageChange={setResultPage}
          itemLabel={t("works")}
          ariaLabel={t("Search result pages")}
        />
        </>
      )}

      {byHand ? (
        <ManualSeriesDialog
          initialTitle={pastedId ? "" : query.trim()}
          language={configuredDefault}
          onClose={() => setByHand(false)}
          onAdded={async (id) => {
            if (dialog.current === BY_HAND) navigate(`/series/${encodeURIComponent(id)}`);
          }}
        />
      ) : null}
      {selected && requester ? (
        <RequestDialog
          work={selected as DiscoverTitle}
          options={requester}
          onClose={() => setSelected(null)}
          onRequested={(request) => {
            setResults((current) => current?.map((work) => work.id === selected.id ? { ...work, title_state: request.state } : work) ?? null);
            setSelected(null);
          }}
        />
      ) : selected && health ? (
        // Opened once the default language is known, never on a guess.
        <AddModal
          work={selected}
          initialLanguage={configuredDefault}
          languageOptions={languageOptions}
          onClose={() => setSelected(null)}
          onAdded={async (id) => {
            await refreshJobs();
            if (dialog.current !== selected.id) return;
            setSelected(null);
            navigate(`/series/${encodeURIComponent(id)}`);
          }}
        />
      ) : null}
    </div>
  );
}

/** Adds a title. With `approval` it answers the requests for it that way. */
export function AddModal({
  work,
  approval,
  initialLanguage,
  languageOptions,
  onClose,
  onAdded,
  onFailed,
}: {
  work: MangaSummary;
  approval?: RequestGroup;
  initialLanguage: string;
  languageOptions: readonly (readonly [string, string])[];
  onClose: () => void;
  onAdded: (id: string) => Promise<void>;
  onFailed?: () => Promise<void>;
}) {
  const { notify } = useApp();
  // A requested comic is followed as a whole run or not at all.
  const comic = isComicTitle(work.id);
  // The request of a collected edition counts books, not issues.
  const comicUnit = work.volume_count ? "book" : "issue";
  const [language, setLanguage] = useState(initialLanguage);
  const [mode, setMode] = useState<MonitorMode>(approval?.monitor_mode ?? "all");
  const [volumes, setVolumes] = useState(formatVolumes(approval?.volumes ?? []));
  const [profiles, setProfiles] = useState<QualityProfile[]>([]);
  const [profile, setProfile] = useState("");
  const [searchNow, setSearchNow] = useState(true);
  const [seriesUnit, setSeriesUnit] = useState<SeriesUnitChoice>(approval?.volumes.length ? "volumes" : "automatic");
  const [libraryRoot, setLibraryRoot] = useState("");
  const [preview, setPreview] = useState<MangaPreview | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (comic) {
      setLoading(false);
      return;
    }
    let cancelled = false;
    setLoading(true);
    api
      .previewManga(work.id, language, CATALOGUE)
      .then((value) => {
        if (!cancelled) setPreview(value);
      })
      .catch((caught) => notify("error", String(caught)))
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [work.id, language]);

  useEffect(() => {
    if (approval) api.qualityProfiles().then(setProfiles).catch(() => undefined); // the default profile applies
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const ended = preview?.status === "ended";
  // More of a series that is there: its language, unit and folder stay.
  const extending = Boolean(approval?.library_manga_id);
  const chosenVolumes = parseVolumes(volumes);

  const save = async () => {
    setSaving(true);
    if (approval) {
      try {
        const { library_manga_id } = await api.approveRequests(approval.external_id, {
          request_ids: approval.requests.map((request) => request.id),
          // Untouched, the server joins the wish with how the series is followed now.
          monitor_mode: extending && mode === approval.monitor_mode ? undefined : mode,
          volumes: chosenVolumes ?? [],
          quality_profile_id: profile ? Number(profile) : null,
          ...(extending ? {} : { language, series_unit: seriesUnit, library_root: libraryRoot || null }),
        });
        notify("success", t("{title} approved.", { title: work.title }));
        await onAdded(library_manga_id);
      } catch (caught) {
        notify("error", caught instanceof Error ? caught.message : String(caught));
        await onFailed?.();
        setSaving(false);
      }
      return;
    }
    try {
      const added = await api.addManga(work.id, CATALOGUE, language, mode, { searchNow, seriesUnit, libraryRoot });
      notify("success", t("{title} added. Metadata and download sources are being fetched in the background.", { title: work.title }));
      await onAdded(added.id);
    } catch (caught) {
      notify("error", String(caught));
      setSaving(false);
    }
  };

  return (
    <Modal
      title={approval ? t("Approve {title}", { title: work.title }) : t("Add {title}", { title: work.title })}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>
            {t("Cancel")}
          </button>
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => void save()}
            disabled={saving || loading || chosenVolumes === null}
            aria-busy={saving}
          >
            {saving ? <Spinner /> : <Icon name="add" />} {saving ? t("Adding…") : approval ? t("Approve") : t("Add to library")}
          </button>
        </>
      }
    >
      {extending ? null : <div className="form-row">
        <label htmlFor="add-series-language">{t("Reading language")}</label>
        <select id="add-series-language" className="input" value={language} onChange={(event) => setLanguage(event.target.value)}>
          {languageOptions.map(([code, label]) => (
            <option key={code} value={code}>
              {label}
            </option>
          ))}
        </select>
        <p className="muted small">
          {comic ? null : t("Chapters are searched in {language} on every enabled source; the language belongs to the release, not to the series.", { language: languageName(language) })}
        </p>
      </div>}
      {loading ? (
        <div className="preview-loading">
          <Spinner />
          <span>{t("Reading the catalogue record…")}</span>
        </div>
      ) : preview ? (
        <div className="preview-summary">
          {preview.volume_count ? (
            <span>
              {tn(preview.volume_count, "{count} volume", "{count} volumes")}
            </span>
          ) : null}
          {preview.chapter_count ? (
            <span>
              {preview.status === "ended" ? tn(preview.chapter_count, "{count} chapter", "{count} chapters") : t("{count} chapters so far", { count: preview.chapter_count })}
            </span>
          ) : null}
          {preview.status ? <span>{statusLabel(preview.status)}</span> : null}
          {ended ? (
            <span className="muted small">
              {t("Ended works are refreshed less often; newly published chapters or volumes are still picked up while monitored.")}
            </span>
          ) : null}
        </div>
      ) : null}
      <div className="form-row">
        <label>{t("Monitor")}</label>
        <div className="option-cards">
          {(comic ? MONITOR_OPTIONS.filter(({ value }) => value === "all" || value === "none") : MONITOR_OPTIONS).map((option) => (
            <button
              key={option.value}
              type="button"
              className={`option-card ${mode === option.value ? "selected" : ""}`}
              aria-pressed={mode === option.value}
              onClick={() => setMode(option.value)}
              title={t(option.description)}
            >
              <strong>{comic ? tu(comicUnit, option.title) : t(option.title)}</strong>
              <span>{comic ? tu(comicUnit, option.description) : t(option.description)}</span>
            </button>
          ))}
        </div>
        {approval?.namesake ? (
          <p className="warn-text small">{t("The library has another run with this name and year. Release names do not tell them apart, so nothing is downloaded unless you choose it here.")}</p>
        ) : null}
      </div>
      {approval && !comic ? (
        <div className="form-row">
          <label htmlFor="approve-volumes">{t("Single volumes to follow as well")}</label>
          <VolumesInput id="approve-volumes" value={volumes} onChange={setVolumes} count={approval.volume_count} />
        </div>
      ) : null}
      {approval && profiles.length ? (
        <div className="form-row">
          <label htmlFor="approve-profile">{t("Quality profile")}</label>
          <select id="approve-profile" className="input" value={profile} onChange={(event) => setProfile(event.target.value)}>
            <option value="">{extending ? t("Leave as it is") : t("None (general settings)")}</option>
            {profiles.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </div>
      ) : null}
      {extending || comic ? null : <div className="form-row">
        <label htmlFor="add-series-unit">{t("Follow in")}</label>
        <select id="add-series-unit" className="input" value={seriesUnit} onChange={(event) => setSeriesUnit(event.target.value as SeriesUnitChoice)}>
          <option value="automatic">{t("Automatic")}</option>
          <option value="volumes">{t("Whole volumes (books)")}</option>
          <option value="chapters">{t("Chapters")}</option>
        </select>
        <p className="muted small">
          {t("A choice made here is saved with the series before its first search.")}{" "}
          {preview?.suggested_unit
            ? t("Tankarr follows the work in whole books or in single chapters, never both, choosing from what the sources actually offer (right now: {unit}).", { unit: preview.suggested_unit === "volumes" ? t("volumes") : t("chapters") })
            : t("Tankarr follows the work in whole books or in single chapters, never both, choosing from what the sources actually offer.")}{" "}
          {t("Extras, omakes and side stories are left out of the index; find them through the manual release search.")}
        </p>
      </div>}
      {extending ? null : <LibraryFolderChoice value={libraryRoot} onChange={setLibraryRoot} />}
      {approval ? null : <div className="form-row add-options">
        <label className="checkbox-row">
          <input
            type="checkbox"
            checked={searchNow}
            disabled={mode === "future" || mode === "on_completion" || mode === "none"}
            onChange={(event) => setSearchNow(event.target.checked)}
          />
          {t("Search for missing chapters as soon as the work is added")}
        </label>
      </div>}
    </Modal>
  );
}
