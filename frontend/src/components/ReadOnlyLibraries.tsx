import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import { Icon, LANGUAGES, Spinner, useApp } from "../components";
import { msg, t, tn } from "../i18n";
import type {
  AdoptGroupRequest,
  AdoptResult,
  AdoptedVolume,
  CatalogueMatch,
  Manga,
  ReadOnlyBook,
  ReadOnlyBookStatus,
  ReadOnlyDuplicate,
  ReadOnlyGroup,
  ReadOnlyJob,
  ReadOnlyLibraryRoot,
  ReadOnlyScan,
  WorkGroup,
} from "../types";

const NEW_SERIES = "__new_local_series__";
const CATALOGUE = "__catalogue_work__";
const POLL_MS = 1000;
// Groups sent per catalogue match request (the server accepts up to 200).
const MATCH_BATCH = 200;

const STATUS_LABELS: Record<ReadOnlyBookStatus, string> = {
  new: msg("New"),
  registered: msg("Adopted"),
  changed: msg("Changed on disk"),
  duplicate: msg("Duplicate"),
  owned: msg("Already owned"),
  conflict: msg("Adopted by another series"),
};

const STATUS_PILLS: Record<ReadOnlyBookStatus, string> = {
  new: "pill-info",
  registered: "pill-success",
  changed: "pill-warn",
  duplicate: "pill-danger",
  owned: "pill-warn",
  conflict: "pill-danger",
};

const VOLUME_STATES: Record<AdoptedVolume["state"], string> = {
  available: msg("Available"),
  changed: msg("Changed on disk"),
  missing: msg("File missing"),
  root_unavailable: msg("Library unavailable"),
};

type CatalogueOption = Pick<WorkGroup, "id" | "title" | "year">;
type CatalogueChoice = { query: string; results: CatalogueOption[] | null; id: string };
type MatchSummary = Record<CatalogueMatch["status"], number>;

function statusLabel(status: ReadOnlyBookStatus) {
  return t(STATUS_LABELS[status]);
}

function volumeStateLabel(state: AdoptedVolume["state"]) {
  return t(VOLUME_STATES[state]);
}

function bookLabel(book: { unit?: string; volume?: string | null; chapter?: string | null }) {
  if (book.unit === "chapter" || (book.unit === undefined && book.chapter)) {
    return t("Chapter {chapter}", { chapter: book.chapter ?? "" });
  }
  return t("Volume {volume}", { volume: book.volume ?? "" });
}

function duplicateLabel(item: ReadOnlyDuplicate) {
  return item.chapter
    ? t("Chapter {chapter} not adopted: {reason}", { chapter: item.chapter, reason: item.reason })
    : t("Volume {volume} not adopted: {reason}", { volume: item.volume ?? "", reason: item.reason });
}

function mappingLabel(group: ReadOnlyGroup) {
  if (group.mapping === "registered") return t("Adopted by {title}", { title: group.suggested_title ?? "" });
  if (group.mapping === "matched") return t("Matches {title}", { title: group.suggested_title ?? "" });
  if (group.mapping === "ambiguous") return t("Several series match: choose one");
  return t("No matching series");
}

function progressLabel(job: ReadOnlyJob<unknown>) {
  const { phase, done, total } = job.progress;
  if (phase === "scanning") return t("Reading the folder: {done} entries so far", { done });
  if (phase === "classifying") return t("Sorting series: {done} of {total}", { done, total: total ?? "?" });
  return t("Adopting series: {done} of {total}", { done, total: total ?? "?" });
}

function matchLabel(match: CatalogueMatch) {
  if (match.status === "matched") {
    const work = match.candidates.find((item) => item.id === match.confident);
    return work?.in_library
      ? t("Catalogue match, already in the library: {title}", { title: work.title })
      : t("Catalogue match: {title}", { title: work?.title ?? "" });
  }
  if (match.status === "choose") return t("No exact catalogue match: choose a work");
  if (match.status === "not_found") return t("Not found in the catalogue");
  return t("Catalogue search failed: {error}", { error: match.error ?? "" });
}

function initialTarget(group: ReadOnlyGroup) {
  return group.suggested_manga_id ?? (group.mapping === "new" ? NEW_SERIES : "");
}

function hasNewBooks(group: ReadOnlyGroup) {
  return group.books.some((book: ReadOnlyBook) => book.status === "new" || book.status === "changed");
}

export default function ReadOnlyLibraries({ library }: { library: Manga[] }) {
  const { notify } = useApp();
  const [roots, setRoots] = useState<ReadOnlyLibraryRoot[] | null>(null);
  const [path, setPath] = useState("");
  const [busy, setBusy] = useState(false);
  const [scan, setScan] = useState<ReadOnlyScan | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [targets, setTargets] = useState<Record<string, string>>({});
  const [catalogue, setCatalogue] = useState<Record<string, CatalogueChoice>>({});
  const [matches, setMatches] = useState<Record<string, CatalogueMatch>>({});
  const [matchSummary, setMatchSummary] = useState<MatchSummary | null>(null);
  const [language, setLanguage] = useState("en");
  const [monitor, setMonitor] = useState(false);
  const [result, setResult] = useState<AdoptResult | null>(null);
  const [volumes, setVolumes] = useState<{ root: ReadOnlyLibraryRoot; items: AdoptedVolume[] } | null>(null);
  const [job, setJob] = useState<ReadOnlyJob<unknown> | null>(null);
  const alive = useRef(true);

  useEffect(
    () => () => {
      alive.current = false;
    },
    [],
  );

  const sortedLibrary = useMemo(
    () => [...library].sort((left, right) => left.title.localeCompare(right.title)),
    [library],
  );

  const refresh = useCallback(async () => {
    try {
      setRoots((await api.readOnlyLibraries()).roots);
    } catch (caught) {
      notify("error", String(caught));
      setRoots([]);
    }
  }, [notify]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    try {
      await action();
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };

  // A small library answers within the request; a large one runs as a job
  // that is followed here and can be cancelled.
  const follow = async <Result,>(started: ReadOnlyJob<Result>): Promise<ReadOnlyJob<Result>> => {
    let current = started;
    while (current.state === "running" && alive.current) {
      setJob(current as ReadOnlyJob<unknown>);
      await new Promise((resolve) => window.setTimeout(resolve, POLL_MS));
      current = await api.readOnlyLibraryJob<Result>(current.id);
    }
    setJob(null);
    if (current.state === "failed") throw new Error(current.error ?? t("The job failed"));
    return current;
  };

  const cancelJob = () => {
    if (!job) return;
    void api.readOnlyLibraryJobCancel(job.id).catch((caught) => notify("error", String(caught)));
  };

  const showPreview = (preview: ReadOnlyScan, preselect: boolean) => {
    setScan(preview);
    setTargets(Object.fromEntries(preview.groups.map((group) => [group.key, initialTarget(group)])));
    setCatalogue({});
    setMatches({});
    setMatchSummary(null);
    setSelected(
      new Set(
        preselect
          ? preview.groups.filter(hasNewBooks).filter((group) => group.mapping !== "ambiguous").map((group) => group.key)
          : [],
      ),
    );
  };

  const scanPreview = async (rootId: string) => {
    const finished = await follow(await api.readOnlyLibraryScanJob(rootId));
    if (finished.state === "cancelled") notify("info", t("Scan cancelled."));
    return finished.result;
  };

  const addRoot = () =>
    run(async () => {
      await api.readOnlyLibraryAdd(path.trim());
      setPath("");
      await refresh();
    });

  const removeRoot = (root: ReadOnlyLibraryRoot) => {
    if (
      !window.confirm(
        t("Forget {label} and its {count} adopted volumes? The files stay where they are.", {
          label: root.label,
          count: root.volumes,
        }),
      )
    ) {
      return;
    }
    void run(async () => {
      await api.readOnlyLibraryRemove(root.id);
      if (scan?.root.id === root.id) setScan(null);
      if (volumes?.root.id === root.id) setVolumes(null);
      await refresh();
    });
  };

  const scanRoot = (root: ReadOnlyLibraryRoot) =>
    run(async () => {
      setResult(null);
      setVolumes(null);
      const preview = await scanPreview(root.id);
      if (preview) showPreview(preview, true);
    });

  const showVolumes = (root: ReadOnlyLibraryRoot) =>
    run(async () => {
      setScan(null);
      setVolumes({ root, items: (await api.readOnlyLibraryVolumes(root.id)).volumes });
    });

  const chosen = scan ? scan.groups.filter((group) => selected.has(group.key)) : [];
  const unmapped = chosen.filter(
    (group) => !targets[group.key] || (targets[group.key] === CATALOGUE && !catalogue[group.key]?.id),
  );

  const adoptRequest = (group: ReadOnlyGroup): AdoptGroupRequest => {
    const target = targets[group.key];
    if (target === NEW_SERIES) return { key: group.key, new_series: { title: group.title, language, authors: group.authors } };
    if (target === CATALOGUE) return { key: group.key, catalogue: { id: catalogue[group.key].id, language } };
    return { key: group.key, target_manga_id: target };
  };

  const adopt = () =>
    run(async () => {
      if (!scan) return;
      const finished = await follow(await api.readOnlyLibraryAdoptJob(scan.root.id, chosen.map(adoptRequest), monitor));
      if (finished.result) setResult(finished.result);
      if (finished.state === "cancelled") notify("info", t("Adoption cancelled. What was already adopted stays adopted."));
      await refresh();
      const preview = await scanPreview(scan.root.id);
      if (preview) showPreview(preview, false);
    });

  const newGroups = scan ? scan.groups.filter((group) => group.mapping === "new") : [];

  // Proposes catalogue works for every group without a library series. A
  // confident match is pre-selected, the others list their candidates; the
  // operator can change any of them and nothing is adopted until Adopt.
  const matchCatalogue = () =>
    run(async () => {
      if (!scan) return;
      const found: CatalogueMatch[] = [];
      for (let start = 0; start < newGroups.length; start += MATCH_BATCH) {
        const batch = newGroups.slice(start, start + MATCH_BATCH).map((group) => ({ key: group.key, title: group.title.slice(0, 200) }));
        found.push(...(await api.readOnlyLibraryCatalogueMatches(scan.root.id, batch)).matches);
        if (!alive.current) return;
      }
      const byKey = new Map(scan.groups.map((group) => [group.key, group]));
      const nextTargets: Record<string, string> = {};
      const nextCatalogue: Record<string, CatalogueChoice> = {};
      for (const match of found) {
        const group = byKey.get(match.key);
        // A choice the operator already made is kept.
        if (!group || (targets[match.key] ?? "") !== initialTarget(group)) continue;
        const works = match.candidates.filter((item) => !item.in_library);
        const confident = match.candidates.find((item) => item.id === match.confident);
        if (confident?.in_library && confident.library_manga_id) {
          nextTargets[match.key] = confident.library_manga_id;
        } else if (works.length) {
          nextTargets[match.key] = CATALOGUE;
          nextCatalogue[match.key] = { query: group.title, results: works, id: confident && !confident.in_library ? confident.id : "" };
        }
      }
      setTargets((current) => ({ ...current, ...nextTargets }));
      setCatalogue((current) => ({ ...current, ...nextCatalogue }));
      setMatches(Object.fromEntries(found.map((match) => [match.key, match])));
      const summary: MatchSummary = { matched: 0, choose: 0, not_found: 0, error: 0 };
      for (const match of found) summary[match.status] += 1;
      setMatchSummary(summary);
    });

  const toggle = (key: string) =>
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });

  const chooseTarget = (group: ReadOnlyGroup, value: string) => {
    setTargets((current) => ({ ...current, [group.key]: value }));
    if (value === CATALOGUE && !catalogue[group.key]) {
      setCatalogue((current) => ({ ...current, [group.key]: { query: group.title, results: null, id: "" } }));
    }
  };

  const updateCatalogue = (key: string, change: Partial<CatalogueChoice>) =>
    setCatalogue((current) => ({ ...current, [key]: { ...current[key], ...change } }));

  const searchCatalogue = (key: string) =>
    run(async () => {
      const query = catalogue[key]?.query.trim() ?? "";
      if (query.length < 2) return;
      const response = await api.search(query);
      const works = (response.works ?? []).filter((work) => work.provider === "catalogue");
      updateCatalogue(key, { results: works, id: works[0]?.id ?? "" });
    });

  return (
    <section className="panel readonly-libraries">
      <header className="readonly-heading">
        <h2>{t("Read-only libraries")}</h2>
        <p className="muted small">
          {t(
            "Adopt an existing collection in place. Tankarr reads it and records its volumes and chapters as owned, without copying, moving, renaming or changing any file. New downloads still go to the managed library.",
          )}
        </p>
      </header>

      <div className="readonly-add">
        <input
          className="input"
          value={path}
          placeholder="/path/to/comics"
          aria-label={t("Folder of the existing library")}
          onChange={(event) => setPath(event.target.value)}
          disabled={busy}
        />
        <button type="button" className="btn" onClick={() => void addRoot()} disabled={busy || !path.trim()}>
          <Icon name="add" /> {t("Add read-only library")}
        </button>
      </div>

      {roots === null ? (
        <Spinner />
      ) : roots.length === 0 ? (
        <p className="muted small">{t("No read-only library yet.")}</p>
      ) : (
        <ul className="readonly-roots">
          {roots.map((root) => (
            <li key={root.id} className="readonly-root">
              <div>
                <strong>{root.label}</strong> <span className="muted small">{root.path}</span>
                <div className="small">
                  <span className={`pill ${root.available ? "pill-success" : "pill-danger"}`}>
                    {root.available ? t("Available") : t("Unavailable")}
                  </span>{" "}
                  {tn(root.volumes, "{count} adopted book", "{count} adopted books")}
                  {root.writable ? (
                    <span className="warn-text">
                      {" · "}
                      {t("Tankarr never writes here, but its user could: mount the folder read-only for a hard guarantee.")}
                    </span>
                  ) : null}
                </div>
              </div>
              <div className="toolbar-group">
                <button type="button" className="btn" onClick={() => void scanRoot(root)} disabled={busy || !root.available}>
                  <Icon name="search" /> {t("Scan")}
                </button>
                <button type="button" className="btn" onClick={() => void showVolumes(root)} disabled={busy || !root.volumes}>
                  <Icon name="library" /> {t("Volumes")}
                </button>
                <button type="button" className="btn-icon" title={t("Forget this library")} onClick={() => removeRoot(root)} disabled={busy}>
                  <Icon name="trash" />
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}

      {job ? (
        <div className="readonly-job small" role="status">
          <Spinner /> <span>{progressLabel(job)}</span>{" "}
          <button type="button" className="btn" onClick={cancelJob}>
            {t("Cancel")}
          </button>
        </div>
      ) : null}

      {result ? (
        <div className="readonly-result small">
          <strong>
            {t("Adopted {registered} books ({updated} updated, {unchanged} already adopted).", {
              registered: result.registered,
              updated: result.updated,
              unchanged: result.unchanged,
            })}
          </strong>
          {result.series
            .filter((item) => item.monitored)
            .map((item) => (
              <div key={item.manga_id} className="muted">
                {t("{title} is monitored.", { title: item.title })}
              </div>
            ))}
          {result.duplicates.map((item) => (
            <div key={`${item.volume ?? ""}-${item.chapter ?? ""}-${item.paths.join("|")}`} className="warn-text">
              {duplicateLabel(item)} · {item.paths.join(", ")}
            </div>
          ))}
          {[...result.conflicts, ...result.unresolved].map((item) => (
            <div key={item.path} className="muted">
              {item.path}: {item.reason}
            </div>
          ))}
          {result.errors.map((item) => (
            <div key={item.group} className="warn-text">
              {item.group}: {item.error}
            </div>
          ))}
        </div>
      ) : null}

      {volumes ? (
        <table className="table readonly-volumes">
          <thead>
            <tr>
              <th>{t("Series")}</th>
              <th>{t("Book")}</th>
              <th>{t("Location")}</th>
              <th>{t("State")}</th>
              <th>{t("Read")}</th>
            </tr>
          </thead>
          <tbody>
            {volumes.items.map((item) => (
              <tr key={item.chapter_id}>
                <td>{item.series_title}</td>
                <td>{bookLabel(item)}</td>
                <td className="muted small">{item.relative_path}</td>
                <td>
                  <span className={`pill ${item.available ? "pill-success" : "pill-danger"}`}>{volumeStateLabel(item.state)}</span>
                </td>
                <td>
                  {item.readable && item.available ? (
                    <a className="btn" href={`#/reader/${encodeURIComponent(item.chapter_id)}`}>
                      <Icon name="comics" /> {t("Read")}
                    </a>
                  ) : (
                    <span className="muted small">
                      {item.readable ? t("Unavailable") : t("Not readable in the built-in reader")}
                    </span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}

      {scan ? (
        <div className="readonly-preview">
          <div className="toolbar-group readonly-preview-actions">
            <span className="muted small">
              {t("{series} series · {volumes} volumes · {chapters} chapters · {fresh} new · {duplicates} duplicates · {unresolved} unresolved · {unsupported} unsupported", {
                series: scan.summary.series,
                volumes: scan.summary.volumes,
                chapters: scan.summary.chapters ?? 0,
                fresh: scan.summary.new,
                duplicates: scan.summary.duplicates,
                unresolved: scan.summary.unresolved,
                unsupported: scan.summary.unsupported,
              })}
            </span>
            <label className="field">
              <span className="field-label">{t("Language of new series")}</span>
              <select className="input" value={language} onChange={(event) => setLanguage(event.target.value)} disabled={busy}>
                {LANGUAGES.map(([code, name]) => (
                  <option key={code} value={code}>
                    {t(name)}
                  </option>
                ))}
              </select>
            </label>
            <label className="checkbox-row">
              <input type="checkbox" checked={monitor} onChange={(event) => setMonitor(event.target.checked)} disabled={busy} />
              {t("Monitor the adopted series")}
            </label>
            <button type="button" className="btn" onClick={() => void matchCatalogue()} disabled={busy || !newGroups.length}>
              <Icon name="search" /> {t("Match new series in the catalogue")}
            </button>
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => void adopt()}
              disabled={busy || !chosen.length || unmapped.length > 0}
            >
              <Icon name="check" /> {t("Adopt {count} selected", { count: chosen.length })}
            </button>
          </div>
          <p className="muted small">
            {monitor
              ? t("Series that are not monitored will monitor all their books: the next monitor pass looks for the ones missing from both libraries. Adopting itself starts no search or download.")
              : t("New series are created unmonitored. Adopting starts no search or download; turn monitoring on for a series to acquire its missing volumes.")}
          </p>
          {matchSummary ? (
            <p className="small" role="status">
              {t("Catalogue: {matched} matched, {choose} need a choice, {missing} not found.", {
                matched: matchSummary.matched,
                choose: matchSummary.choose,
                missing: matchSummary.not_found,
              })}
              {matchSummary.error ? (
                <span className="warn-text"> {t("{count} could not be searched.", { count: matchSummary.error })}</span>
              ) : null}
            </p>
          ) : null}

          {scan.groups.map((group) => {
            const target = targets[group.key] ?? "";
            const candidateIds = new Set(group.candidates.map((item) => item.id));
            const search = catalogue[group.key];
            const match = matches[group.key];
            const owned = match ? match.candidates.filter((item) => item.in_library && item.id !== match.confident) : [];
            return (
              <section key={group.key} className={`import-group ${selected.has(group.key) ? "" : "disabled"}`}>
                <header className="import-group-heading">
                  <label className="checkbox-row">
                    <input type="checkbox" checked={selected.has(group.key)} onChange={() => toggle(group.key)} disabled={busy} />
                    <strong>{group.title}</strong>
                  </label>
                  <span className={`small ${group.mapping === "ambiguous" ? "warn-text" : "muted"}`}>{mappingLabel(group)}</span>
                </header>
                <label className="field import-target-field">
                  <span className="field-label">{t("Target series")}</span>
                  <select
                    className="input"
                    value={target}
                    onChange={(event) => chooseTarget(group, event.target.value)}
                    disabled={busy || group.mapping === "registered"}
                  >
                    <option value="">{t("Select a series…")}</option>
                    <option value={NEW_SERIES}>{t("Create new local series")}</option>
                    <option value={CATALOGUE}>{t("Add a work from the catalogue…")}</option>
                    {group.candidates.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.title} · {item.language.toUpperCase()}
                      </option>
                    ))}
                    {sortedLibrary
                      .filter((item) => !candidateIds.has(item.id))
                      .map((item) => (
                        <option key={item.id} value={item.id}>
                          {item.title} · {item.preferred_language.toUpperCase()}
                        </option>
                      ))}
                  </select>
                </label>
                {match ? (
                  <div className={`small ${match.status === "matched" ? "muted" : "warn-text"}`}>
                    {matchLabel(match)}
                    {owned.length
                      ? ` · ${t("Already in the library: {titles}", { titles: owned.map((item) => item.title).join(", ") })}`
                      : null}
                  </div>
                ) : null}
                {target === CATALOGUE && search ? (
                  <div className="readonly-catalogue toolbar-group">
                    <input
                      className="input"
                      value={search.query}
                      aria-label={t("Search the catalogue")}
                      onChange={(event) => updateCatalogue(group.key, { query: event.target.value })}
                      disabled={busy}
                    />
                    <button
                      type="button"
                      className="btn"
                      onClick={() => void searchCatalogue(group.key)}
                      disabled={busy || search.query.trim().length < 2}
                    >
                      <Icon name="search" /> {t("Search")}
                    </button>
                    {search.results === null ? null : search.results.length === 0 ? (
                      <span className="muted small">{t("No catalogue work found.")}</span>
                    ) : (
                      <select
                        className="input"
                        value={search.id}
                        aria-label={t("Catalogue work")}
                        onChange={(event) => updateCatalogue(group.key, { id: event.target.value })}
                        disabled={busy}
                      >
                        {search.id ? null : <option value="">{t("Choose a work…")}</option>}
                        {search.results.map((work) => (
                          <option key={work.id} value={work.id}>
                            {work.title}
                            {work.year ? ` (${work.year})` : ""}
                          </option>
                        ))}
                      </select>
                    )}
                  </div>
                ) : null}
                <ul className="readonly-books small">
                  {group.books.map((book) => (
                    <li key={book.path}>
                      <span className={`pill ${STATUS_PILLS[book.status]}`}>{statusLabel(book.status)}</span> {bookLabel(book)}{" "}
                      <span className="muted">{book.path}</span>
                    </li>
                  ))}
                  {group.unresolved.map((item) => (
                    <li key={item.path} className="muted">
                      {item.path}: {item.reason}
                    </li>
                  ))}
                </ul>
              </section>
            );
          })}

          {scan.missing.length ? (
            <details className="small">
              <summary>{tn(scan.missing.length, "{count} adopted file is missing", "{count} adopted files are missing")}</summary>
              <ul>
                {scan.missing.map((item) => (
                  <li key={item.path}>
                    {item.title} · {bookLabel(item)} · <span className="muted">{item.path}</span>
                  </li>
                ))}
              </ul>
            </details>
          ) : null}
          {scan.unsupported.length ? (
            <details className="small">
              <summary>{tn(scan.unsupported.length, "{count} file not adopted", "{count} files not adopted")}</summary>
              <ul>
                {scan.unsupported.map((item) => (
                  <li key={item.path}>
                    <span className="muted">{item.path}</span>: {item.reason}
                  </li>
                ))}
              </ul>
            </details>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
