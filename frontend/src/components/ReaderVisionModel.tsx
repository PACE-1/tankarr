import { useCallback, useEffect, useState } from "react";

import { api } from "../api";
import { Icon, StatusPill } from "../components";
import type { ReaderVisionStatus } from "../types";
import { t } from "../i18n";

/** Models offered by the local vision model server, with a download for the
 * ones it does not hold yet. Renders nothing until a server address is saved. */
export function ReaderVisionModel() {
  const [status, setStatus] = useState<ReaderVisionStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);

  const loadStatus = useCallback(async () => {
    try {
      setStatus(await api.readerVision());
      setStatusError(null);
    } catch (caught) {
      setStatusError(String(caught));
    }
  }, []);

  useEffect(() => {
    void loadStatus();
  }, [loadStatus]);

  // Poll only while the model server is fetching a model.
  const downloading = status?.download?.status === "downloading";
  useEffect(() => {
    if (!downloading) return;
    const timer = window.setInterval(() => void loadStatus(), 3000);
    return () => window.clearInterval(timer);
  }, [downloading, loadStatus]);

  const download = async (model: string) => {
    setStarting(true);
    setDownloadError(null);
    try {
      setStatus(await api.downloadReaderVisionModel(model));
    } catch (caught) {
      setDownloadError(String(caught));
      void loadStatus();
    } finally {
      setStarting(false);
    }
  };

  if (!status) {
    return statusError ? (
      <div className="form-row setting-test-row">
        <p className="warn-text setting-test-result">{statusError}</p>
      </div>
    ) : null;
  }
  if (!status.configured) return null;
  if (!status.reachable) {
    return (
      <div className="form-row setting-test-row">
        <p className="warn-text setting-test-result">{t("Model server unreachable")}</p>
      </div>
    );
  }

  const current = status.download;
  const rows = [...status.models];
  if (status.model && !status.installed && !rows.some((row) => row.model === status.model)) {
    rows.push({ model: status.model, tested: false, installed: false });
  }
  const ready = status.installed || (current?.status === "done" && current.model === status.model);

  return (
    <div className="form-row setting-test-row">
      {rows.map((row) => {
        const progress = current?.model === row.model ? current : null;
        return (
          <div key={row.model} className="setting-field-actions setting-test-result">
            <strong>{row.model}</strong>
            <StatusPill kind={row.tested ? "info" : "muted"}>
              {row.tested ? t("Tested") : t("Not tested")}
            </StatusPill>
            {progress?.status === "downloading" ? (
              <span className="muted small" role="status">
                {progress.total > 0
                  ? `${Math.min(100, Math.floor((progress.completed / progress.total) * 100))}%`
                  : t("Downloading…")}
              </span>
            ) : row.installed || progress?.status === "done" ? (
              <StatusPill kind="success">{t("Installed")}</StatusPill>
            ) : (
              <>
                {progress?.status === "failed" ? (
                  <span className="warn-text small">{t("Download failed")}</span>
                ) : null}
                <button
                  type="button"
                  className="btn btn-small"
                  disabled={starting || downloading}
                  onClick={() => void download(row.model)}
                >
                  <Icon name="download" size={14} /> {t("Download")}
                </button>
              </>
            )}
          </div>
        );
      })}
      {ready ? (
        <p className="muted small setting-test-result">{t("Vision model ready")}</p>
      ) : (
        <p className="warn-text setting-test-result">
          {t("The configured model is not installed on the model server")}
        </p>
      )}
      {downloadError ? <p className="warn-text setting-test-result">{downloadError}</p> : null}
      {statusError ? <p className="warn-text setting-test-result">{statusError}</p> : null}
    </div>
  );
}
