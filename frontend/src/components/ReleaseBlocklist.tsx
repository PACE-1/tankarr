import { useEffect, useState } from "react";
import { api } from "../api";
import { Icon, Pagination, formatBytes, formatDate, useApp } from "../components";
import { t } from "../i18n";
import type { ReleaseBlock } from "../types";
import { LoadError } from "./LoadError";

const PAGE_SIZE = 10;

/** Releases that automatic searches skip after a failed download. */
export default function ReleaseBlocklist() {
  const { notify } = useApp();
  const [blocks, setBlocks] = useState<ReleaseBlock[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  const [busy, setBusy] = useState(false);

  const refresh = async () => {
    try {
      setBlocks(await api.releaseBlocklist());
      setError(null);
    } catch (caught) {
      setError(String(caught));
    }
  };

  useEffect(() => {
    void refresh();
  }, []);

  const change = async (action: () => Promise<unknown>, success: string) => {
    setBusy(true);
    try {
      await action();
      notify("success", success);
      await refresh();
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  if (!blocks.length && !error) return null;
  const current = Math.min(page, Math.max(1, Math.ceil(blocks.length / PAGE_SIZE)));

  return (
    <section className="panel release-blocklist" aria-label={t("Release blocklist")}>
      <h2>{t("Release blocklist")}</h2>
      {error ? <LoadError message={t("Release blocklist unavailable: {error}", { error })} retryLabel={t("Retry blocklist")} retry={() => void refresh()} hasData={blocks.length > 0} /> : null}
      {blocks.length ? <>
        <p className="muted">{t("Automatic searches skip these releases because their download failed. Remove one to allow it again.")}</p>
        <ul className="alert-list">
          {blocks.slice((current - 1) * PAGE_SIZE, current * PAGE_SIZE).map((block) => (
            <li key={block.info_hash} className="alert-row release-block">
              <div>
                <strong>{block.title}</strong>
                <div className="muted small">
                  {[block.manga_title, block.indexer, block.size_bytes ? formatBytes(block.size_bytes) : null, formatDate(block.created_at)].filter(Boolean).join(" · ")}
                </div>
                <div className="muted small">{block.reason}</div>
              </div>
              <button type="button" className="btn btn-small" disabled={busy} aria-label={t("Allow {title} again", { title: block.title })}
                onClick={() => void change(() => api.unblockRelease(block.info_hash), t("Release removed from the blocklist."))}>
                {t("Remove")}
              </button>
            </li>
          ))}
        </ul>
        <Pagination page={current} pageSize={PAGE_SIZE} total={blocks.length} onPageChange={setPage} itemLabel={t("blocked releases")} ariaLabel={t("Blocklist pages")} />
        <button type="button" className="btn btn-danger" disabled={busy} onClick={() => {
          if (window.confirm(t("Clear the whole blocklist? Automatic searches may grab these releases again."))) {
            void change(() => api.clearReleaseBlocklist(), t("Release blocklist cleared."));
          }
        }}>
          <Icon name="trash" /> {t("Clear blocklist ({count})", { count: blocks.length })}
        </button>
      </> : null}
    </section>
  );
}
