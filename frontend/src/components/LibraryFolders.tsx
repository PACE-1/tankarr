import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Icon, StatusPill, formatBytes, useApp } from "../components";
import { t, tn } from "../i18n";
import { SERIES_CATEGORIES, categoryLabel, type SeriesCategory } from "../seriesCategory";
import type { LibraryRoot } from "../types";
import { LoadError } from "./LoadError";

const ROUTED = SERIES_CATEGORIES.filter((category) => category !== "unknown");

type Draft = { id: string | null; path: string; label: string; categories: SeriesCategory[]; reader: string; shareReadonly: boolean };

export function folderLabel(root: LibraryRoot): string {
  return root.main ? t("Main library") : root.label;
}

/** Settings → General: where the files of new series go. */
export default function LibraryFolders() {
  const { notify } = useApp();
  const [roots, setRoots] = useState<LibraryRoot[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    try {
      setRoots((await api.libraryRoots()).roots);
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
    const options = { label: current.label.trim(), categories: current.categories, reader_library: current.reader.trim() };
    void run(
      () => (current.id === null
        ? api.addLibraryRoot({ path: current.path.trim(), ...options, ...(current.shareReadonly ? { share_readonly: true } : {}) })
        : api.updateLibraryRoot(current.id, options)),
      current.id === null ? t("Library folder added.") : t("Library folder saved."),
    );
  };

  const owner = (category: SeriesCategory) =>
    roots.find((root) => root.id !== draft?.id && root.categories.includes(category));

  return (
    <section className="panel settings-section" aria-label={t("Library folders")}>
      <h2>{t("Library folders")}</h2>
      <p className="muted">
        {t("Add a folder to keep some series apart, for example comics on another disk. Every series lives in one folder. Series that are already in the library stay where they are.")}
      </p>
      {error ? <LoadError message={error} retryLabel={t("Retry")} retry={() => void refresh()} hasData={roots.length > 0} /> : null}
      <ul className="library-folders">
        {roots.map((root) => (
          <li key={root.id} className="library-folder">
            <div className="library-folder-body">
              <strong>{folderLabel(root)}</strong>{" "}
              {root.available ? null : <StatusPill kind="danger" title={root.reason ?? undefined}>{t("Not available")}</StatusPill>}
              <div className="muted small">{root.path}</div>
              <div className="muted small">
                {[
                  tn(root.series, "{count} series", "{count} series"),
                  root.free_bytes === null ? null : t("{size} free", { size: formatBytes(root.free_bytes) }),
                  root.main
                    ? t("New series, unless another folder takes their kind")
                    : root.categories.length
                      ? t("New series: {kinds}", { kinds: root.categories.map(categoryLabel).join(", ") })
                      : t("Only series you put here by hand"),
                ].filter(Boolean).join(" · ")}
              </div>
              {root.available ? null : <div className="warn-text small">{t("Its series are left untouched until the folder is back.")}</div>}
            </div>
            {root.main ? null : (
              <div className="library-folder-actions">
                <button type="button" className="btn btn-small" disabled={busy} aria-label={t("Edit {title}", { title: root.label })}
                  onClick={() => setDraft({ id: root.id, path: root.path, label: root.label, categories: root.categories, reader: root.reader_library, shareReadonly: false })}>
                  <Icon name="edit" /> {t("Edit")}
                </button>
                <button type="button" className="btn btn-small" disabled={busy || root.series > 0} aria-label={t("Remove {name}", { name: root.label })}
                  title={root.series > 0 ? t("This folder still holds series.") : undefined}
                  onClick={() => {
                    if (window.confirm(t("Stop using this folder? Its files and its recycle bin stay on disk."))) {
                      void run(() => api.removeLibraryRoot(root.id), t("Library folder removed."));
                    }
                  }}>
                  <Icon name="trash" /> {t("Remove")}
                </button>
              </div>
            )}
          </li>
        ))}
      </ul>
      {draft ? (
        <form className="panel" onSubmit={(event) => { event.preventDefault(); save(draft); }}>
          <div className="form-row">
            <label htmlFor="library-folder-path">{t("Folder")}</label>
            <input id="library-folder-path" className="input" value={draft.path} disabled={busy || draft.id !== null} placeholder="/path/to/comics" required
              onChange={(event) => setDraft({ ...draft, path: event.target.value })} />
            <p className="muted small">{t("An existing folder, as Tankarr sees it. In Docker, mount it into the container first. It must not be inside another library, download or data folder.")}</p>
          </div>
          {draft.id === null ? (
            <div className="form-row">
              <label className="checkbox-row">
                <input type="checkbox" checked={draft.shareReadonly} disabled={busy} aria-describedby="library-folder-share-help"
                  onChange={(event) => setDraft({ ...draft, shareReadonly: event.target.checked })} />
                {t("Save new series next to a read-only library")}
              </label>
              <p id="library-folder-share-help" className="muted small">{t("Only needed when this folder is also a read-only library. Tankarr never changes, renames or deletes the books that are already there.")}</p>
            </div>
          ) : null}
          <div className="form-row">
            <label htmlFor="library-folder-label">{t("Name")}</label>
            <input id="library-folder-label" className="input" maxLength={120} value={draft.label} disabled={busy}
              onChange={(event) => setDraft({ ...draft, label: event.target.value })} />
          </div>
          <div className="form-row" role="group" aria-labelledby="library-folder-kinds">
            <label id="library-folder-kinds">{t("New series that go here")}</label>
            <div className="library-folder-kinds">
              {ROUTED.map((category) => {
                const taken = owner(category);
                return (
                  <label key={category} className="checkbox-row">
                    <input type="checkbox" checked={draft.categories.includes(category)} disabled={busy || Boolean(taken)}
                      onChange={(event) => setDraft({
                        ...draft,
                        categories: event.target.checked ? [...draft.categories, category] : draft.categories.filter((item) => item !== category),
                      })} />
                    {categoryLabel(category)}
                    {taken ? <span className="muted small">({taken.label})</span> : null}
                  </label>
                );
              })}
            </div>
            <p className="muted small">{t("Used once, when a series is added. You can choose another folder in the Add dialog.")}</p>
          </div>
          <div className="form-row">
            <label htmlFor="library-folder-reader">{t("This folder in the reader")}</label>
            <input id="library-folder-reader" className="input" maxLength={300} value={draft.reader} disabled={busy}
              onChange={(event) => setDraft({ ...draft, reader: event.target.value })} />
            <p className="muted small">{t("Stump and Grimmory: the path of this folder as the reader sees it. Komga: the ID of its library. Kavita and the built-in reader need nothing here.")}</p>
          </div>
          <div className="toolbar-group">
            <button type="submit" className="btn btn-primary" disabled={busy || !draft.path.trim()}>
              <Icon name="check" /> {t("Save folder")}
            </button>
            <button type="button" className="btn" disabled={busy} onClick={() => setDraft(null)}>{t("Cancel")}</button>
          </div>
        </form>
      ) : (
        <button type="button" className="btn" onClick={() => setDraft({ id: null, path: "", label: "", categories: [], reader: "", shareReadonly: false })}>
          <Icon name="add" /> {t("Add library folder")}
        </button>
      )}
    </section>
  );
}
