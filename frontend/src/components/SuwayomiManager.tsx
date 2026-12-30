import { useCallback, useEffect, useMemo, useState } from "react";

import { api } from "../api";
import { Icon, StatusPill } from "../components";
import { serverUrl } from "../serverUrl";
import type { SuwayomiExtension, SuwayomiRuntimeStatus, SuwayomiSourceTest } from "../types";
import { msg, t, tn } from "../i18n";

function formatBytes(value: number) {
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} KiB`;
  return `${(value / (1024 * 1024)).toFixed(0)} MiB`;
}

function formatUptime(seconds: number | null) {
  if (seconds === null) return null;
  if (seconds < 90) return t("{count}s", { count: seconds });
  if (seconds < 5400) return t("{count} min", { count: Math.round(seconds / 60) });
  if (seconds < 172800) return t("{count} h", { count: (seconds / 3600).toFixed(1) });
  return t("{count} d", { count: Math.round(seconds / 86400) });
}

const LANGUAGE_LABELS: Record<string, string> = {
  all: msg("Multi-language"),
  en: msg("English"),
  it: msg("Italian"),
  es: msg("Spanish"),
  fr: msg("French"),
  de: msg("German"),
  "pt-br": msg("Portuguese (BR)"),
  pt: msg("Portuguese"),
  ja: msg("Japanese"),
  ko: msg("Korean"),
  zh: msg("Chinese"),
  ru: msg("Russian"),
  id: msg("Indonesian"),
  tr: msg("Turkish"),
  pl: msg("Polish"),
  vi: msg("Vietnamese"),
  th: msg("Thai"),
  ar: msg("Arabic"),
};

function languageLabel(code: string) {
  const label = LANGUAGE_LABELS[code];
  return label ? t(label) : code.toUpperCase();
}

const VERDICT_ORDER: Record<SuwayomiSourceTest["verdict"], number> = {
  good: 0,
  partial: 1,
  slow: 2,
  empty: 3,
  unreachable: 4,
};

const VERDICT_KIND: Record<SuwayomiSourceTest["verdict"], "success" | "warn" | "danger" | "muted"> = {
  good: "success",
  partial: "warn",
  slow: "warn",
  empty: "muted",
  unreachable: "danger",
};

export function SuwayomiManager({
  mode,
  languages,
  publicUrl,
}: {
  mode: string;
  languages: string[];
  publicUrl?: string;
}) {
  const managed = mode !== "external";
  const [status, setStatus] = useState<SuwayomiRuntimeStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [action, setAction] = useState<string | null>(null);
  const [actionResult, setActionResult] = useState<string | null>(null);
  const [showLog, setShowLog] = useState(false);

  const [language, setLanguage] = useState<string>(languages[0] ?? "en");
  const [storeLanguages, setStoreLanguages] = useState<{ code: string; extensions: number }[]>([]);
  const [extraLanguages, setExtraLanguages] = useState<string[]>([]);
  const [extensions, setExtensions] = useState<SuwayomiExtension[] | null>(null);
  const [extensionsError, setExtensionsError] = useState<string | null>(null);
  const [extensionsLoading, setExtensionsLoading] = useState(false);
  const [filter, setFilter] = useState("");
  const [pending, setPending] = useState<Set<string>>(new Set());

  const [testResults, setTestResults] = useState<SuwayomiSourceTest[] | null>(null);
  const [testing, setTesting] = useState(false);
  const [testError, setTestError] = useState<string | null>(null);
  const [testProgress, setTestProgress] = useState<{ done: number; total: number } | null>(null);

  const loadStatus = useCallback(async () => {
    try {
      const next = await api.suwayomiStatus();
      setStatus(next);
      setStatusError(null);
      return next;
    } catch (caught) {
      setStatusError(String(caught));
      return null;
    }
  }, []);

  useEffect(() => {
    void loadStatus();
  }, [loadStatus]);

  // A local status read does not start the JVM. Poll quickly only while it
  // is actually changing; otherwise once a minute is enough to show Idle.
  useEffect(() => {
    const busy =
      action !== null ||
      extensionsLoading ||
      Boolean(status?.installing) ||
      Boolean(status?.running && !status?.ready);
    const timer = window.setInterval(() => void loadStatus(), busy ? 3000 : 60000);
    return () => window.clearInterval(timer);
  }, [action, extensionsLoading, status?.installing, status?.running, status?.ready, loadStatus]);

  const loadExtensions = useCallback(
    async (refresh = false, force = false) => {
      if (!managed || (!force && !status?.ready)) return;
      setExtensionsLoading(true);
      setExtensionsError(null);
      try {
        const result = await api.suwayomiExtensions(language, refresh);
        setExtensions(result.extensions);
      } catch (caught) {
        setExtensionsError(String(caught));
      } finally {
        setExtensionsLoading(false);
      }
    },
    [language, managed, status?.ready],
  );

  useEffect(() => {
    void loadExtensions(false);
  }, [loadExtensions]);

  useEffect(() => {
    if (!managed || !status?.ready) return;
    void api
      .suwayomiLanguages()
      .then((payload) => setStoreLanguages(payload.languages))
      .catch(() => setStoreLanguages([]));
  }, [managed, status?.ready]);

  const runAction = async (name: string, call: () => Promise<SuwayomiRuntimeStatus>, done: (s: SuwayomiRuntimeStatus) => string) => {
    setAction(name);
    setActionResult(null);
    try {
      const next = await call();
      setStatus(next);
      setActionResult(done(next));
    } catch (caught) {
      setActionResult(String(caught));
    } finally {
      setAction(null);
      void loadStatus();
    }
  };

  const install = () =>
    runAction("install", () => api.suwayomiInstall(), (next) =>
      next.ready
        ? t("Suwayomi {version} is running · {extensions} ready", { version: next.version ?? "", extensions: tn(next.default_extensions?.length ?? 0, "{count} default extension", "{count} default extensions") })
        : t("Suwayomi {version} installed but not ready yet: {error}", { version: next.version ?? "", error: next.last_error ?? t("still starting") }),
    );
  const restart = () =>
    runAction("restart", () => api.suwayomiRestart(), (next) =>
      next.ready ? t("Suwayomi restarted.") : t("Restarted, not ready yet: {error}", { error: next.last_error ?? t("still starting") }),
    );
  const stop = () => runAction("stop", () => api.suwayomiStop(), () => t("Suwayomi stopped."));
  const updateNow = () =>
    runAction("update", () => api.suwayomiUpdateNow(), (next) => {
      const result = (next.maintenance?.result ?? {}) as { server?: { updated_to?: string; latest?: string }; extensions_updated?: string[]; error?: string };
      if (result.error) return t("Update check failed: {error}", { error: result.error });
      const parts = [
        result.server?.updated_to ? t("server updated to {version}", { version: result.server.updated_to }) : t("server {version} is current", { version: next.version ?? "" }),
        tn(result.extensions_updated?.length ?? 0, "{count} extension updated", "{count} extensions updated"),
      ];
      return parts.join(" · ");
    });

  const setExtension = async (item: SuwayomiExtension, installed: boolean) => {
    if (!installed && !window.confirm(t("Remove the extension {name}? Its sources stop being searched.", { name: item.name }))) return;
    setPending((current) => new Set(current).add(item.pkg_name));
    try {
      const result = await api.suwayomiSetExtension(item.pkg_name, installed);
      setExtensions((current) =>
        (current ?? []).map((entry) =>
          entry.pkg_name === item.pkg_name
            ? { ...entry, installed: result.installed, has_update: result.has_update }
            : entry,
        ),
      );
    } catch (caught) {
      setExtensionsError(String(caught));
    } finally {
      setPending((current) => {
        const next = new Set(current);
        next.delete(item.pkg_name);
        return next;
      });
    }
  };

  const testSources = async () => {
    setTesting(true);
    setTestError(null);
    setTestResults([]);
    setTestProgress(null);
    try {
      await api.suwayomiTestSourcesStream(
        language === "*" ? languages[0] ?? "en" : language,
        (event) => {
          if (event.type === "start") {
            setTestProgress({ done: 0, total: event.count });
          } else if (event.type === "result") {
            setTestProgress((progress) =>
              progress ? { done: progress.done + 1, total: progress.total } : progress,
            );
            setTestResults((current) =>
              [...(current ?? []), event].sort(
                (a, b) =>
                  (VERDICT_ORDER[a.verdict] ?? 9) - (VERDICT_ORDER[b.verdict] ?? 9) ||
                  (a.average_seconds ?? 99) - (b.average_seconds ?? 99),
              ),
            );
          }
        },
      );
    } catch (caught) {
      setTestError(String(caught));
    } finally {
      setTesting(false);
      setTestProgress(null);
    }
  };

  const languageTabs = useMemo(() => {
    const tabs = [...languages, ...extraLanguages.filter((code) => !languages.includes(code))];
    if (language !== "*" && !tabs.includes(language)) tabs.push(language);
    return tabs;
  }, [languages, extraLanguages, language]);
  const otherLanguages = useMemo(
    () => storeLanguages.filter((item) => item.code !== "all" && !languageTabs.includes(item.code)),
    [storeLanguages, languageTabs],
  );

  const visibleExtensions = useMemo(() => {
    const needle = filter.trim().toLowerCase();
    return (extensions ?? []).filter(
      (item) => !needle || item.name.toLowerCase().includes(needle) || item.pkg_name.includes(needle),
    );
  }, [extensions, filter]);
  const installedCount = (extensions ?? []).filter((item) => item.installed).length;

  const openLink = publicUrl ? (
    <a className="btn btn-small" href={publicUrl} target="_blank" rel="noreferrer">
      <Icon name="external" size={14} /> {t("Open Suwayomi")}
    </a>
  ) : null;

  if (!managed) {
    return (
      <div className="form-row setting-test-row">
        <div className="setting-field-actions">{openLink}</div>
        <p className="muted small setting-test-result">
          {t("External mode: Tankarr connects to the Suwayomi server configured above and uses whatever extensions are installed there. Switch to Managed to let Tankarr run and maintain Suwayomi itself.")}
        </p>
      </div>
    );
  }

  const busy = action !== null || Boolean(status?.installing);

  return (
    <div className="suwayomi-manager">
      <div className="form-row setting-test-row">
        <div className="setting-field-actions">
          <StatusPill
            kind={
              status?.ready
                ? "success"
                : status?.activity === "crashed"
                  ? "danger"
                  : status?.running || status?.activity === "maintenance"
                    ? "warn"
                    : status?.activity === "idle"
                      ? "muted"
                      : status?.installed
                        ? "warn"
                        : "muted"
            }
          >
            {status === null
              ? statusError
                ? t("Status unavailable")
                : t("Checking runtime…")
              : status.installing
                ? status.install_progress ?? t("Installing…")
                : status.ready
                  ? t("Running") + (status.version ? ` · ${status.version}` : "")
                  : status.running
                    ? t("Starting…")
                    : status.activity === "maintenance"
                      ? t("Maintenance")
                      : status.activity === "idle"
                        ? t("Idle") + (status.version ? ` · ${status.version}` : "")
                        : status.activity === "crashed"
                          ? t("Not running") + (status.version ? ` · ${status.version}` : "")
                          : status.installed
                            ? t("Stopped") + (status.version ? ` · ${status.version}` : "")
                            : t("Not installed")}
          </StatusPill>
          {status?.installed ? (
            <span className="muted small">
              {formatBytes(status.jar_size_bytes)} {t("JAR · heap")} {status.heap_mb} {t("MiB")}
              {status.uptime_seconds !== null && status.running ? ` · ${t("up {duration}", { duration: formatUptime(status.uptime_seconds) })}` : ""}
              {status.restarts ? ` · ${tn(status.restarts, "{count} restart", "{count} restarts")}` : ""}
              {status.latest_version && status.latest_version !== status.version ? ` · ${t("{version} available", { version: status.latest_version })}` : status.latest_version ? " · " + t("up to date") : ""}
              {status.pinned_version ? ` · ${t("tested with {version}", { version: status.pinned_version })}` : ""}
            </span>
          ) : null}
        </div>
        {status?.installed && !status.extension_store ? (
          <p className="banner banner-warn">
            {t("No extension repository configured: Suwayomi has nothing to install sources from. Enter the index URL of a repository you trust in {field} above and save.", { field: t("Extension repository") })}
          </p>
        ) : null}
        <p className="muted small setting-test-result">
          {t("Tankarr downloads the official Suwayomi-Server JAR from its GitHub release, verifies the published SHA-256 checksum, and runs it inside this container. Its web interface answers on the container's port 4567, behind your Tankarr login; publish that port to open it from your network (set the public URL under Suwayomi if you map it elsewhere). Extensions come only from the repository you configure: Install adds every safe extension it offers for your enabled languages, and you stay free to add or remove any extension below.")}
        </p>
        <div className="setting-field-actions">
          <button
            type="button"
            className="btn btn-primary btn-small"
            disabled={busy || status?.writable === false}
            onClick={() => void install()}
          >
            <Icon name="download" size={14} />
            {action === "install" || status?.installing
              ? t("Installing…")
              : status?.installed
                ? t("Update / reinstall")
                : t("Install Suwayomi")}
          </button>
          <button
            type="button"
            className="btn btn-small"
            disabled={busy || !status?.installed || !status?.running}
            title={t("Check GitHub for a new server release and update installed extensions now; Tankarr does this every day by itself")}
            onClick={() => void updateNow()}
          >
            <Icon name="refresh" size={14} /> {action === "update" ? t("Updating…") : status?.update_available ? t("Update to {version}", { version: status.latest_version }) : t("Check updates")}
          </button>
          <button
            type="button"
            className="btn btn-small"
            disabled={busy || !status?.installed}
            onClick={() => void restart()}
          >
            <Icon name="refresh" size={14} /> {status?.running ? t("Restart") : t("Start")}
          </button>
          <button
            type="button"
            className="btn btn-small"
            disabled={busy || !status?.running}
            onClick={() => void stop()}
          >
            <Icon name="close" size={14} /> {t("Stop")}
          </button>
          {status?.ready && status.exposed ? openLink : null}
          <a className="btn btn-small" href={status?.release_page ?? "https://github.com/Suwayomi/Suwayomi-Server/releases"} target="_blank" rel="noreferrer">
            <Icon name="external" size={14} /> {t("Releases")}
          </a>
          <button type="button" className="btn btn-small" onClick={() => setShowLog((value) => !value)}>
            <Icon name={showLog ? "chevronDown" : "chevronRight"} size={14} /> {t("Log")}
          </button>
        </div>
        {status?.writable === false ? (
          <p className="warn-text setting-test-result">
            {t("The Tankarr config directory is not writable; Suwayomi cannot be installed.")}
          </p>
        ) : null}
        {status?.activity === "idle" ? (
          <p className="muted small setting-test-result">
            {t("Suwayomi is stopped to save memory. It starts when a download, a source search, a chapter fetch, or the release monitor needs it, then stops again after {minutes} minutes with nothing in progress.", { minutes: status.idle_shutdown_minutes ?? 10 })}
          </p>
        ) : null}
        {status?.last_error && !status.ready && status.activity !== "idle" ? (
          <p className="warn-text setting-test-result">{status.last_error}</p>
        ) : null}
        {actionResult ? <p className="muted small setting-test-result">{actionResult}</p> : null}
        {statusError ? <p className="warn-text setting-test-result">{statusError}</p> : null}
        {showLog ? (
          <pre className="suwayomi-log">
            {(status?.log_tail ?? []).length ? (status?.log_tail ?? []).join("\n") : t("No log output yet.")}
          </pre>
        ) : null}
      </div>

      <div className="form-row setting-test-row">
        <div className="setting-field-actions suwayomi-language-tabs">
          <span className="muted small">{t("Extensions")}</span>
          {languageTabs.map((code) => (
            <button
              key={code}
              type="button"
              className={`btn btn-small${language === code ? " btn-primary" : ""}`}
              onClick={() => setLanguage(code)}
            >
              {languageLabel(code)}
            </button>
          ))}
          <button
            type="button"
            className={`btn btn-small${language === "*" ? " btn-primary" : ""}`}
            onClick={() => setLanguage("*")}
          >
            {t("All languages")}
          </button>
          {otherLanguages.length ? (
            <select
              className="input input-small"
              value=""
              onChange={(event) => {
                const code = event.target.value;
                if (!code) return;
                setExtraLanguages((current) => (current.includes(code) ? current : [...current, code]));
                setLanguage(code);
              }}
            >
              <option value="">{t("Other language…")}</option>
              {otherLanguages.map((item) => (
                <option key={item.code} value={item.code}>
                  {languageLabel(item.code)} ({item.extensions})
                </option>
              ))}
            </select>
          ) : null}
          <input
            className="input input-small"
            placeholder={t("Filter by name…")}
            value={filter}
            onChange={(event) => setFilter(event.target.value)}
          />
          <button
            type="button"
            className="btn btn-small"
            disabled={extensionsLoading || !status?.ready}
            onClick={() => void loadExtensions(true)}
          >
            <Icon name="refresh" size={14} /> {t("Refresh store")}
          </button>
        </div>
        {!status?.ready ? (
          <p className="muted small setting-test-result">
            {status?.activity === "idle"
              ? t("Suwayomi is idle. Showing extensions starts it; it stops again once you leave it unused.")
              : t("Extensions can be managed once Suwayomi is installed and running.")}
            {status?.installed && status.activity === "idle" ? (
              <>
                {" "}
                <button
                  type="button"
                  className="btn btn-small"
                  disabled={extensionsLoading}
                  onClick={() => void loadExtensions(false, true)}
                >
                  {extensionsLoading ? t("Starting…") : t("Show extensions")}
                </button>
              </>
            ) : null}
          </p>
        ) : extensionsError ? (
          <p className="warn-text setting-test-result">{extensionsError}</p>
        ) : extensions === null || extensionsLoading ? (
          <p className="muted small setting-test-result">{t("Loading extensions…")}</p>
        ) : (
          <>
            <p className="muted small setting-test-result">
              {t("{installed} installed · {available} available for {language}. Multi-language extensions (MangaDex, MangaFire, Webtoons…) serve every language you enable.", { installed: installedCount, available: extensions.length, language: language === "*" ? t("all languages") : languageLabel(language) })}
            </p>
            <div className="suwayomi-extension-list">
              {visibleExtensions.map((item) => (
                <div key={item.pkg_name} className={`suwayomi-extension${item.installed ? " installed" : ""}`}>
                  {item.icon_url ? (
                    <img src={serverUrl(item.icon_url)} alt="" className="suwayomi-extension-icon" loading="lazy" />
                  ) : (
                    <span className="suwayomi-extension-icon placeholder" />
                  )}
                  <div className="suwayomi-extension-body">
                    <div className="suwayomi-extension-title">
                      <strong>{item.name}</strong>
                      <span className="muted small">{languageLabel(item.language)}{item.version ? ` · ${item.version}` : ""}</span>
                    </div>
                    <div className="suwayomi-extension-badges">
                      {item.nsfw ? <StatusPill kind="warn">NSFW</StatusPill> : null}
                      {item.has_update ? <StatusPill kind="info">{t("Update available")}</StatusPill> : null}
                      {item.obsolete ? <StatusPill kind="danger">{t("Obsolete")}</StatusPill> : null}
                    </div>
                  </div>
                  {!item.installed || item.has_update ? (
                    <button
                      type="button"
                      className="btn btn-small btn-primary"
                      disabled={pending.has(item.pkg_name) || (!item.installed && item.obsolete)}
                      onClick={() => void setExtension(item, true)}
                    >
                      {pending.has(item.pkg_name) ? "…" : item.installed ? t("Update") : t("Install")}
                    </button>
                  ) : null}
                  {item.installed ? (
                    <button
                      type="button"
                      className="btn btn-small"
                      disabled={pending.has(item.pkg_name)}
                      onClick={() => void setExtension(item, false)}
                    >
                      {pending.has(item.pkg_name) && !item.has_update ? "…" : t("Remove")}
                    </button>
                  ) : null}
                </div>
              ))}
              {visibleExtensions.length === 0 ? <p className="muted small">{t("No extension matches.")}</p> : null}
            </div>
          </>
        )}
      </div>

      <div className="form-row setting-test-row">
        <div className="setting-field-actions">
          <button
            type="button"
            className="btn btn-small"
            disabled={testing || !status?.ready}
            onClick={() => void testSources()}
          >
            <Icon name="check" size={14} />{" "}
            {testing
              ? testProgress
                ? t("Testing sources… {done}/{total}", { done: testProgress.done, total: testProgress.total })
                : t("Testing sources…")
              : t("Test sources")}
          </button>
          <span className="muted small">
            {t("Searches three well-known titles on every enabled source for {language} and reports coverage and latency from this network.", { language: languageLabel(language === "*" ? languages[0] ?? "en" : language) })}
          </span>
        </div>
        {testError ? <p className="warn-text setting-test-result">{testError}</p> : null}
        {testResults ? (
          <table className="table suwayomi-test-table">
            <thead>
              <tr>
                <th>{t("Source")}</th>
                <th>{t("Verdict")}</th>
                <th>{t("Hits")}</th>
                <th>{t("Avg")}</th>
                <th>{t("Detail")}</th>
              </tr>
            </thead>
            <tbody>
              {testResults.map((row) => (
                <tr key={row.id}>
                  <td>{row.name}</td>
                  <td>
                    <StatusPill kind={VERDICT_KIND[row.verdict]}>{row.verdict}</StatusPill>
                  </td>
                  <td>
                    {row.hits}/{row.probes}
                  </td>
                  <td>{row.average_seconds !== null ? `${row.average_seconds}s` : "—"}</td>
                  <td className="muted small">{row.error ?? ""}</td>
                </tr>
              ))}
              {testResults.length === 0 ? (
                <tr>
                  <td colSpan={5} className="muted">
                    {t("No enabled sources for this language.")}
                  </td>
                </tr>
              ) : null}
            </tbody>
          </table>
        ) : null}
      </div>
    </div>
  );
}
