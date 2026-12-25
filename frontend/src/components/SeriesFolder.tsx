import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import { Modal, StatusPill, formatBytes, useApp } from "../components";
import { msg, t } from "../i18n";
import type { LibraryMove, LibraryRoot } from "../types";
import { folderLabel } from "./LibraryFolders";

/** The library folders, or an empty list while they are unknown. */
function useLibraryRoots(): LibraryRoot[] {
  const [roots, setRoots] = useState<LibraryRoot[]>([]);
  useEffect(() => {
    let cancelled = false;
    api.libraryRoots()
      .then((value) => { if (!cancelled) setRoots(value.roots); })
      .catch(() => undefined); // the page works without this detail
    return () => { cancelled = true; };
  }, []);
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

const POLL_MS = 3000;
const STATES: Record<LibraryMove["state"], string> = {
  queued: msg("Waiting to be moved"),
  copying: msg("Copying the files"),
  publishing: msg("Putting the files in place"),
  cleaning: msg("Moved; removing the old files"),
  failed: msg("The move stopped. Nothing was changed."),
};

/** Series page: the library folder of the series, and moving it to another. */
export function SeriesFolder({ mangaId, title, rootId, onMoved }: {
  mangaId: string;
  title: string;
  rootId?: string | null;
  onMoved: () => void;
}) {
  const { notify } = useApp();
  const roots = useLibraryRoots();
  const several = roots.length > 1;
  const [move, setMove] = useState<LibraryMove | null>(null);
  const [target, setTarget] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const active = move !== null && move.state !== "failed";
  const done = useRef(onMoved);
  done.current = onMoved;

  const refresh = useCallback(async () => {
    const { moves } = await api.libraryMoves();
    return moves.find((item) => item.manga_id === mangaId) ?? null;
  }, [mangaId]);

  useEffect(() => {
    if (!several) return;
    let cancelled = false;
    refresh().then((value) => { if (!cancelled) setMove(value); }).catch(() => undefined);
    return () => { cancelled = true; };
  }, [several, refresh]);

  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    const timer = window.setInterval(() => {
      refresh()
        .then((value) => {
          if (cancelled) return;
          setMove(value);
          if (value === null) done.current();
        })
        .catch(() => undefined); // asked again at the next tick
    }, POLL_MS);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [active, refresh]);

  if (!several) return null;
  const currentId = rootId ?? roots.find((item) => item.main)?.id;
  const current = roots.find((item) => item.id === currentId);
  const others = roots.filter((item) => item.id !== currentId);

  const run = async (action: () => Promise<LibraryMove | null>) => {
    setBusy(true);
    try {
      setMove(await action());
      setTarget(null);
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="series-folder small">
      <span className="muted" title={current?.path}>
        {t("Folder: {name}", { name: current ? folderLabel(current) : "?" })}
      </span>
      {current && !current.available ? <StatusPill kind="danger" title={current.reason ?? undefined}>{t("Not available")}</StatusPill> : null}
      {move ? (
        <>
          <span className={move.state === "failed" ? "warn-text" : "muted"} role="status">
            {t(STATES[move.state])}
            {move.state === "copying" && move.bytes_total > 0
              ? ` · ${t("{done} of {total}", { done: formatBytes(move.bytes_done), total: formatBytes(move.bytes_total) })}`
              : ""}
            {move.message ? ` · ${move.message}` : ""}
          </span>
          {move.state === "queued" || move.state === "copying" || move.state === "failed" ? (
            <button type="button" className="btn btn-small" disabled={busy}
              onClick={() => void run(async () => { await api.cancelLibraryMove(move.id); return null; })}>
              {move.state === "failed" ? t("Dismiss") : t("Cancel move")}
            </button>
          ) : null}
        </>
      ) : null}
      {!active && current?.available ? (
        <button type="button" className="btn btn-small" disabled={busy}
          onClick={() => setTarget(others.find((item) => item.available)?.id ?? "")}>
          {t("Move to another folder")}
        </button>
      ) : null}
      {target !== null ? (
        <Modal
          title={t("Move {title}", { title })}
          onClose={() => setTarget(null)}
          footer={
            <>
              <button type="button" className="btn" onClick={() => setTarget(null)}>{t("Cancel")}</button>
              <button type="button" className="btn btn-primary" disabled={busy || !target}
                onClick={() => void run(() => api.moveSeries(mangaId, target))}>
                {t("Move series")}
              </button>
            </>
          }
        >
          <div className="form-row">
            <label htmlFor="series-folder-target">{t("New library folder")}</label>
            <select id="series-folder-target" className="input" value={target} onChange={(event) => setTarget(event.target.value)}>
              {others.map((item) => (
                <option key={item.id} value={item.id} disabled={!item.available}>
                  {item.available ? folderLabel(item) : t("{name} (not available)", { name: folderLabel(item) })}
                </option>
              ))}
            </select>
          </div>
          <p className="muted small">
            {t("The files are copied and checked first; the originals are deleted last. You can leave this page. Files that Tankarr does not know stay in the old folder. A reader may show the books as new.")}
          </p>
        </Modal>
      ) : null}
    </div>
  );
}
