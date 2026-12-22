import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Icon, formatBytes, useApp } from "../components";
import { t, tn } from "../i18n";
import type { LibraryOrphanFolder, LibraryOrphans } from "../types";

const NAMED_FOLDERS = 10;

/** Files no series claims. They are recycled only after the list is confirmed. */
export default function LibraryOrphanFiles({ onRecycled }: { onRecycled: () => Promise<void> }) {
  const { notify } = useApp();
  const [orphans, setOrphans] = useState<LibraryOrphans | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setOrphans(await api.libraryOrphans());
    } catch {
      setOrphans(null);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const recycle = async (folders: LibraryOrphanFolder[]) => {
    const files = folders.reduce((total, folder) => total + folder.files, 0);
    const bytes = folders.reduce((total, folder) => total + folder.bytes, 0);
    const names = folders.slice(0, NAMED_FOLDERS).map((folder) => `• ${folder.folder} (${folder.files})`);
    if (folders.length > NAMED_FOLDERS) names.push(t("and {count} more folders", { count: folders.length - NAMED_FOLDERS }));
    const question = tn(files, "Move {count} untracked file ({size}) to the recycle bin?", "Move {count} untracked files ({size}) to the recycle bin?", { size: formatBytes(bytes) });
    if (!window.confirm(`${question}\n\n${names.join("\n")}`)) return;
    setBusy(true);
    try {
      const result = await api.recycleLibraryOrphans(folders);
      if (result.errors.length) notify("error", result.errors.join("; "));
      else notify("success", tn(result.recycled, "Moved {count} untracked file to the recycle bin.", "Moved {count} untracked files to the recycle bin."));
      await onRecycled();
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      // Also after an error: a refused list is out of date.
      await load();
      setBusy(false);
    }
  };

  if (!orphans?.count) return null;
  return (
    <section className="panel">
      <h2>{t("Untracked library files")}</h2>
      <p className="muted small">
        {tn(orphans.count, "{count} file on disk that no series in Tankarr claims. The reader still serves it, so Tankarr and the reader disagree until it is removed. It is usually left by a series deleted without its files.", "{count} files on disk that no series in Tankarr claims. The reader still serves them, so Tankarr and the reader disagree until they are removed. They are usually left by a series deleted without its files.")}
      </p>
      <ul className="alert-list">
        {orphans.folders.map((folder) => (
          <li key={folder.folder} className="alert-row">
            <div>
              <strong>{folder.folder}</strong>
              <div className="muted small">
                {tn(folder.files, "{count} file", "{count} files")} · {formatBytes(folder.bytes)} ·{" "}
                {folder.sample.join(", ")}
                {folder.files > folder.sample.length ? " …" : ""}
              </div>
            </div>
            <button type="button" className="btn btn-danger" disabled={busy} onClick={() => void recycle([folder])}>
              <Icon name="trash" /> {t("Move to recycle bin")}
            </button>
          </li>
        ))}
      </ul>
      {orphans.folders.length > 1 ? (
        <button type="button" className="btn btn-danger" disabled={busy} onClick={() => void recycle(orphans.folders)}>
          <Icon name="trash" /> {t("Move all listed files to the recycle bin")}
        </button>
      ) : null}
    </section>
  );
}
