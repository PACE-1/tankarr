import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { api } from "../api";
import { formatDate, useAppActions } from "../components";
import type { ReadingList } from "../types";
import { t, tn } from "../i18n";

/** A user's AniList list. Its planned titles become requests. */
export function ReadingListPanel() {
  const { notify } = useAppActions();
  // Undefined until the server has answered.
  const [list, setList] = useState<ReadingList | null | undefined>();
  const [username, setUsername] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let current = true;
    api.readingList().then((answer) => { if (current) setList(answer.list); }).catch(() => undefined);
    return () => { current = false; };
  }, []);
  if (list === undefined) return null;

  const run = async (action: () => Promise<ReadingList | null>) => {
    setBusy(true);
    try {
      setList(await action());
      setUsername("");
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };
  const link = (name: string) => run(async () => (await api.linkReadingList(name)).list);

  return (
    <section className="panel" aria-labelledby="reading-list">
      <h2 id="reading-list">{t("Reading list")}</h2>
      <p className="muted small">
        {t("Name your public AniList list, and the titles you plan to read become requests, as far as your limit allows. Tankarr reads the list and changes nothing on AniList.")}
      </p>
      {list ? (
        <>
          <p role="status">
            <strong>{list.username}</strong>{" · "}
            {list.last_run_at ? t("Last read {date}", { date: formatDate(list.last_run_at) }) : t("Will be read within a few minutes")}
          </p>
          {list.error ? <p className="small">{list.error}</p> : null}
          {list.last_run_at && !list.error ? (
            <p className="small">
              {tn(list.requested, "{count} title requested.", "{count} titles requested.")}{" "}
              {list.waiting ? tn(list.waiting, "{count} title waits.", "{count} titles wait.") : null}
            </p>
          ) : null}
          <div className="user-actions">
            <button type="button" className="btn" disabled={busy} onClick={() => void link(list.username)}>{t("Read it again")}</button>
            <button type="button" className="btn" disabled={busy} onClick={() => void run(async () => { await api.unlinkReadingList(); return null; })}>{t("Remove list")}</button>
          </div>
        </>
      ) : (
        <form
          className="reading-list-form"
          onSubmit={(event: FormEvent) => { event.preventDefault(); void link(username.trim()); }}
        >
          <label htmlFor="reading-list-name">{t("AniList user name")}</label>
          <input id="reading-list-name" className="input" autoComplete="off" required minLength={2} maxLength={50} value={username} onChange={(event) => setUsername(event.target.value)} />
          <button type="submit" className="btn btn-primary" disabled={busy || username.trim().length < 2}>{t("Use this list")}</button>
        </form>
      )}
    </section>
  );
}
