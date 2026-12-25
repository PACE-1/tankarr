import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { anilistApi } from "../anilistApi";
import { msg, t, tn } from "../i18n";
import type { AniListPreview, AniListStatus } from "../types";
import { Icon, formatDate } from "../components";

const REASONS: Record<AniListPreview["unchanged"][number]["reason"], string> = {
  no_id: msg("No AniList ID is stored for this series"),
  unknown: msg("AniList does not list this title as a manga"),
  not_listed: msg("Not on your AniList list"),
  private: msg("Private entry on AniList"),
  finished: msg("Already finished on AniList"),
  numbering: msg("AniList counts fewer chapters or volumes"),
  up_to_date: msg("AniList is already as far or further"),
};

/** Reading progress sent to the user's own AniList list. Hidden until an
 * administrator has entered the AniList application in Settings. */
export function AniListProgress() {
  const [status, setStatus] = useState<AniListStatus | null>(null);
  const [preview, setPreview] = useState<AniListPreview | null>(null);
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    anilistApi.anilistProgress().then((result) => { if (!cancelled) setStatus(result); }).catch(() => undefined);
    return () => { cancelled = true; };
  }, []);

  if (!status || (!status.available && !status.connected)) return null;

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
      // A preview may have found out that the connection has ended.
      await anilistApi.anilistProgress().then(setStatus).catch(() => undefined);
    } finally {
      setBusy(false);
    }
  };
  const update = (action: () => Promise<AniListStatus>) => run(async () => {
    setStatus(await action());
    setPreview(null);
  });
  const connect = (event: FormEvent) => {
    event.preventDefault();
    void update(async () => {
      const next = await anilistApi.connectAniList(code.trim());
      setCode("");
      return next;
    });
  };

  const ready = status.connected && !status.stopped;
  return (
    <details className="panel anilist-progress" open={status.stopped || undefined}>
      <summary>
        {t("AniList progress")}
        <span className="muted small">{" · "}{status.stopped ? t("Stopped") : status.enabled ? t("On") : t("Off")}</span>
      </summary>
      <p className="muted small">{t("Sends the chapters and volumes you finish here to your own AniList list. Only titles already on your list are changed, and progress never goes down. Private and finished titles are left alone. AniList may show the updates in your activity.")}</p>
      {status.connected ? <p>{t("Connected as {name}", { name: status.name ?? "" })}</p> : null}
      {status.stopped ? (
        <div className="banner banner-warn" role="alert">{t("AniList no longer accepts this connection, so nothing is sent. Connect again to go on.")}</div>
      ) : null}
      {error ? <div className="banner banner-danger" role="alert">{error}</div> : null}

      {!ready && status.available ? (
        <form onSubmit={connect}>
          <ol>
            <li>
              <a href={status.authorize_url ?? undefined} target="_blank" rel="noopener noreferrer">
                {t("Get a code from AniList")} <Icon name="external" size={13} />
              </a>
            </li>
            <li>
              <label htmlFor="anilist-code">{t("Paste the code here")}</label>
              <input id="anilist-code" className="input" value={code} autoComplete="off" autoCapitalize="none" spellCheck={false} onChange={(event) => setCode(event.target.value)} />
            </li>
          </ol>
          <button type="submit" className="btn btn-primary" disabled={busy || !code.trim()}>{t("Connect")}</button>
        </form>
      ) : null}

      {ready && status.enabled ? (
        <p className="small" role="status">
          {status.last_sent_at ? t("Last update sent {date}.", { date: formatDate(status.last_sent_at) }) : t("Nothing has been sent yet.")}
          {status.waiting ? ` ${tn(status.waiting, "{count} title waits to be sent.", "{count} titles wait to be sent.")}` : ""}
          {status.failed ? ` ${tn(status.failed, "{count} title could not be sent; the next book you finish tries again.", "{count} titles could not be sent; the next book you finish tries again.")}` : ""}
        </p>
      ) : null}

      {ready && !status.enabled && preview ? (
        <div role="status">
          <p>{preview.changes.length ? t("Starting now would change this on AniList:") : t("Starting now would change nothing on AniList. Books you finish from now on are sent.")}</p>
          <ul className="anilist-preview">
            {preview.changes.map((item) => (
              <li key={`${item.manga_id}-${item.unit}`}>
                <strong>{item.title}</strong>{" "}
                {item.unit === "chapters"
                  ? t("chapter {before} → {after}", { before: item.before, after: item.after })
                  : t("volume {before} → {after}", { before: item.before, after: item.after })}
              </li>
            ))}
          </ul>
          {preview.unchanged.length ? (
            <details>
              <summary>{tn(preview.unchanged.length, "{count} title stays as it is", "{count} titles stay as they are")}</summary>
              <ul className="anilist-preview">
                {preview.unchanged.map((item) => <li key={item.manga_id}><strong>{item.title}</strong> {t(REASONS[item.reason])}</li>)}
              </ul>
            </details>
          ) : null}
        </div>
      ) : null}

      {status.connected ? (
        <div className="anilist-actions">
          {ready && !status.enabled ? (
            preview && status.available
              ? <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void update(() => anilistApi.switchAniList(true))}>{t("Start sending")}</button>
              : <button type="button" className="btn btn-primary" disabled={busy || !status.available} onClick={() => void run(async () => setPreview(await anilistApi.previewAniList()))}>{t("Show what would change")}</button>
          ) : null}
          {status.enabled ? <button type="button" className="btn" disabled={busy} onClick={() => void update(() => anilistApi.switchAniList(false))}>{t("Turn off")}</button> : null}
          <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => void update(anilistApi.disconnectAniList)}>{t("Disconnect")}</button>
        </div>
      ) : null}
      {status.connected ? <p className="muted small">{t("Disconnecting deletes the access Tankarr stores. To withdraw the permission itself, also remove the application in your AniList settings.")}</p> : null}
    </details>
  );
}
