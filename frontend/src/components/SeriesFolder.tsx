import { useEffect, useState } from "react";
import { api } from "../api";
import { StatusPill } from "../components";
import { t } from "../i18n";
import type { LibraryRoot } from "../types";
import { folderLabel } from "./LibraryFolders";

/** The library folders, or an empty list while they are unknown. */
function useLibraryRoots(enabled = true): LibraryRoot[] {
  const [roots, setRoots] = useState<LibraryRoot[]>([]);
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    api.libraryRoots()
      .then((value) => { if (!cancelled) setRoots(value.roots); })
      .catch(() => undefined); // the page works without this detail
    return () => { cancelled = true; };
  }, [enabled]);
  return roots;
}

/** Add dialog: shown only when there is a choice. */
export function LibraryFolderChoice({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const roots = useLibraryRoots();
  if (roots.length < 2) return null;
  return (
    <div className="form-row">
      <label htmlFor="add-series-folder">{t("Library folder")}</label>
      <select id="add-series-folder" className="input" value={value} onChange={(event) => onChange(event.target.value)}>
        <option value="">{t("Automatic, by kind of series")}</option>
        {roots.map((root) => (
          <option key={root.id} value={root.id} disabled={!root.available}>
            {root.available ? folderLabel(root) : t("{name} (not available)", { name: folderLabel(root) })}
          </option>
        ))}
      </select>
    </div>
  );
}

/** Series page: names the folder of a series outside the main library. */
export function SeriesFolder({ rootId }: { rootId?: string | null }) {
  const root = useLibraryRoots(Boolean(rootId)).find((item) => item.id === rootId);
  if (!root) return null;
  return root.available ? (
    <StatusPill kind="muted" title={root.path}>{t("Folder: {name}", { name: root.label })}</StatusPill>
  ) : (
    <StatusPill kind="danger" title={root.reason ?? undefined}>{t("Folder {name} is not available", { name: root.label })}</StatusPill>
  );
}
