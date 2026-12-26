import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import { appKeysApi } from "../appKeysApi";
import { Icon, formatDate, useAppActions } from "../components";
import { t } from "../i18n";
import { serverUrl } from "../serverUrl";
import type { AppKeyList, AppKeyScope } from "../types";

function scopeLabel(scope: AppKeyScope) {
  if (scope === "reading") return t("Reading: the library, the books and your bookmarks");
  if (scope === "requests") return t("Requests: catalogue search and requests");
  if (scope === "metrics") return t("Metrics: Prometheus");
  return t("Release push: announce releases");
}

/** Limited keys for other applications. The key itself is shown once. */
export default function AppKeys() {
  const { notify } = useAppActions();
  const [list, setList] = useState<AppKeyList | null>(null);
  const [name, setName] = useState("");
  const [chosen, setChosen] = useState<AppKeyScope[]>([]);
  const [created, setCreated] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => setList(await appKeysApi.list()), []);
  useEffect(() => {
    load().catch((caught) => notify("error", String(caught)));
  }, [load, notify]);

  const run = async (action: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await action();
      await load();
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };
  const create = (event: FormEvent) => {
    event.preventDefault();
    setCreated(null);
    void run(async () => {
      setCreated((await appKeysApi.create(name, chosen)).key);
      setName("");
      setChosen([]);
    });
  };

  return (
    <div className="app-keys">
      <strong>{t("App keys")}</strong>
      <p className="muted small">
        {t("A key lets one application do one part of what you can do. Give each application its own, and delete the key when you stop using the application.")}
      </p>
      <p className="muted small">
        {t("A reader app with OPDS uses this address, your user name, and a key for reading as the password:")}{" "}
        <code>{window.location.origin + serverUrl("/opds")}</code>
      </p>
      {list?.sign_in_days ? (
        <p className="muted small">{t("Your keys work for {days} days after your last sign-in here. Sign in again to keep them working.", { days: list.sign_in_days })}</p>
      ) : null}
      {created ? (
        <div className="banner">
          <span>{t("Copy the key now. It is not shown again.")}</span>
          <code className="api-key-value" aria-label={t("New key")}>{created}</code>
        </div>
      ) : null}
      {list?.keys.map((key) => (
        <div key={key.id} className="user-actions app-key">
          <strong>{key.name}</strong>
          <span className="muted small">
            {key.own ? null : `${key.username} · `}
            {key.scopes.map(scopeLabel).join(" · ")} · {formatDate(key.created_at)}
          </span>
          <button
            type="button"
            className="btn btn-small"
            disabled={busy}
            aria-label={t("Delete key {name}", { name: key.name })}
            onClick={() => {
              if (window.confirm(t("Delete the key {name}? The application using it stops working at once.", { name: key.name }))) {
                setCreated(null);
                void run(() => appKeysApi.remove(key.id));
              }
            }}
          >
            <Icon name="trash" size={14} /> {t("Delete")}
          </button>
        </div>
      ))}
      {list ? (
        <form className="app-key-form" onSubmit={create}>
          <label>
            {t("Application")}
            <input className="input" required maxLength={100} autoComplete="off" value={name} onChange={(event) => setName(event.target.value)} />
          </label>
          {list.scopes.map((scope) => (
            <label key={scope} className="app-key-scope">
              <input
                type="checkbox"
                checked={chosen.includes(scope)}
                onChange={(event) => setChosen((current) => event.target.checked ? [...current, scope] : current.filter((item) => item !== scope))}
              />
              {scopeLabel(scope)}
            </label>
          ))}
          <button type="submit" className="btn btn-small" disabled={busy || !name.trim() || chosen.length === 0}>{t("Create key")}</button>
        </form>
      ) : null}
    </div>
  );
}
