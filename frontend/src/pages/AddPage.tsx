import { FormEvent, useEffect, useState } from "react";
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
import { LoadError } from "../components/LoadError";
import { LibraryFolderChoice } from "../components/SeriesFolder";
import { genreLabel, statusLabel } from "../discoverLabels";
import type { MangaPreview, MangaSummary, MonitorMode, SeriesUnitChoice } from "../types";
import { workYears } from "../workYears";
import { t, tn } from "../i18n";

const CATALOGUE = "catalogue";
const RESULT_PAGE_SIZE = 20;

export default function AddPage({ initialQuery }: { initialQuery: string }) {
  const { health, notify, refreshJobs } = useApp();
  const [query, setQuery] = useState(initialQuery);
  const [results, setResults] = useState<MangaSummary[] | null>(null);
  const [errors, setErrors] = useState<{ provider: string; error: string }[]>([]);
  const [failed, setFailed] = useState<string | null>(null);
  const [searching, setSearching] = useState(false);
  const [selected, setSelected] = useState<MangaSummary | null>(null);
  const [resultPage, setResultPage] = useState(1);

  const enabledLanguageCodes = health?.search_languages?.length ? health.search_languages : ["en"];
  const languageOptions = LANGUAGES.filter(([code]) => enabledLanguageCodes.includes(code));
  const configuredDefault = enabledLanguageCodes.includes(health?.default_language ?? "")
    ? health!.default_language
    : enabledLanguageCodes[0] ?? "en";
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
          {t("Search by title, then choose the language you want to read. Download sources are matched automatically.")}
        </span>
      </div>

      {errors.map((item, index) => (
        <div key={`${item.provider}:${index}`} className="banner banner-warn">
          <Icon name="alert" /> {item.provider}: {item.error}
        </div>
      ))}

      {failed !== null ? (
        <LoadError message={failed} retryLabel={t("Retry")} retry={() => void runSearch(initialQuery)} loading={searching} hasData={results !== null} />
      ) : null}
      {searching ? (
        <Spinner />
      ) : results === null && failed !== null ? null : results === null ? (
        <EmptyState
          icon="search"
          title={t("Search the catalogue")}
          hint={t("Type a title in any language. The translation language is chosen per series when you add it.")}
        />
      ) : results.length === 0 ? (
        <EmptyState
          icon="search"
          title={t("No works found")}
          hint={t("Try the original title, a romanized title, or paste the MangaBaka page URL.")}
        />
      ) : (
        <>
        <div className="result-list">
          {results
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
                  {work.in_library ? <StatusPill kind="muted">{t("In library")}</StatusPill> : null}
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
                {work.in_library ? (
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
          total={results.length}
          onPageChange={setResultPage}
          itemLabel={t("works")}
          ariaLabel={t("Search result pages")}
        />
        </>
      )}

      {selected ? (
        <AddModal
          work={selected}
          initialLanguage={configuredDefault}
          languageOptions={languageOptions}
          onClose={() => setSelected(null)}
          onAdded={async (id) => {
            setSelected(null);
            await refreshJobs();
            navigate(`/series/${encodeURIComponent(id)}`);
          }}
        />
      ) : null}
    </div>
  );
}

export function AddModal({
  work,
  initialLanguage,
  languageOptions,
  onClose,
  onAdded,
}: {
  work: MangaSummary;
  initialLanguage: string;
  languageOptions: readonly (readonly [string, string])[];
  onClose: () => void;
  onAdded: (id: string) => Promise<void>;
}) {
  const { notify } = useApp();
  const [language, setLanguage] = useState(initialLanguage);
  const [mode, setMode] = useState<MonitorMode>("all");
  const [searchNow, setSearchNow] = useState(true);
  const [seriesUnit, setSeriesUnit] = useState<SeriesUnitChoice>("automatic");
  const [libraryRoot, setLibraryRoot] = useState("");
  const [preview, setPreview] = useState<MangaPreview | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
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

  const ended = preview?.status === "ended";

  const save = async () => {
    setSaving(true);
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
      title={t("Add {title}", { title: work.title })}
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
            disabled={saving || loading}
            aria-busy={saving}
          >
            {saving ? <Spinner /> : <Icon name="add" />} {saving ? t("Adding…") : t("Add to library")}
          </button>
        </>
      }
    >
      <div className="form-row">
        <label htmlFor="add-series-language">{t("Reading language")}</label>
        <select id="add-series-language" className="input" value={language} onChange={(event) => setLanguage(event.target.value)}>
          {languageOptions.map(([code, label]) => (
            <option key={code} value={code}>
              {label}
            </option>
          ))}
        </select>
        <p className="muted small">
          {t("Chapters are searched in {language} on every enabled source; the language belongs to the release, not to the series.", { language: languageName(language) })}
        </p>
      </div>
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
          {MONITOR_OPTIONS.map((option) => (
            <button
              key={option.value}
              type="button"
              className={`option-card ${mode === option.value ? "selected" : ""}`}
              aria-pressed={mode === option.value}
              onClick={() => setMode(option.value)}
              title={t(option.description)}
            >
              <strong>{t(option.title)}</strong>
              <span>{t(option.description)}</span>
            </button>
          ))}
        </div>
      </div>
      <div className="form-row">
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
      </div>
      <LibraryFolderChoice value={libraryRoot} onChange={setLibraryRoot} />
      <div className="form-row add-options">
        <label className="checkbox-row">
          <input
            type="checkbox"
            checked={searchNow}
            disabled={mode === "future" || mode === "on_completion" || mode === "none"}
            onChange={(event) => setSearchNow(event.target.checked)}
          />
          {t("Search for missing chapters as soon as the work is added")}
        </label>
      </div>
    </Modal>
  );
}
