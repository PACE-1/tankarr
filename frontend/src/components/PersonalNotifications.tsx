import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { api } from "../api";
import { useAppActions } from "../components";
import type { PersonalChannel, PersonalEvent, PersonalNotifications as Channels } from "../types";
import { msg, t } from "../i18n";

const EVENTS: { event: PersonalEvent; label: string }[] = [
  { event: "approved", label: msg("A request is approved") },
  { event: "declined", label: msg("A request is declined") },
  { event: "available", label: msg("A request can be read") },
];

function ChannelForm({ channel, server, onSaved }: {
  channel: PersonalChannel; server: string; onSaved: (channels: Channels) => void;
}) {
  const { notify } = useAppActions();
  const [address, setAddress] = useState("");
  const [events, setEvents] = useState(channel.events);
  const [busy, setBusy] = useState(false);
  const ntfy = channel.channel === "ntfy";
  const name = ntfy ? "ntfy" : "Discord";
  const id = `notify-${channel.channel}`;

  const run = async (action: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await action();
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };
  const save = (next: string | null) => run(async () => {
    onSaved(await api.setPersonalChannel(channel.channel, next, events));
    setAddress("");
    notify("success", t("Notifications saved"));
  });
  const test = () => run(async () => {
    const { ok } = await api.testPersonalChannel(channel.channel);
    notify(ok ? "success" : "error", ok ? t("Test sent. Look for it in {name}.", { name }) : t("{name} did not accept the test.", { name }));
  });

  return (
    <form
      className="panel personal-channel"
      aria-label={name}
      onSubmit={(event: FormEvent) => { event.preventDefault(); void save(address.trim() || null); }}
    >
      <h3>{name}</h3>
      <div className="form-row">
        <label htmlFor={id}>{ntfy ? t("Topic") : t("Discord webhook URL")}</label>
        <input
          id={id}
          className="input"
          autoComplete="off"
          aria-describedby={`${id}-hint`}
          placeholder={channel.configured ? t("Saved, ends with {hint}", { hint: channel.hint ?? "" }) : ""}
          value={address}
          onChange={(event) => setAddress(event.target.value)}
        />
        <p id={`${id}-hint`} className="muted small">
          {ntfy
            ? t("Think of a topic that is hard to guess and subscribe to it in the ntfy app, on the server {server}.", { server })
            : t("In your own Discord server: Channel settings → Integrations → Webhooks.")}
        </p>
      </div>
      <fieldset className="check-list">
        <legend>{t("Tell me when")}</legend>
        {EVENTS.map(({ event, label }) => (
          <label key={event}>
            <input
              type="checkbox"
              checked={events.includes(event)}
              onChange={() => setEvents((current) => current.includes(event) ? current.filter((item) => item !== event) : [...current, event])}
            />
            {t(label)}
          </label>
        ))}
      </fieldset>
      <div className="user-actions">
        <button type="submit" className="btn btn-primary" disabled={busy || (!channel.configured && !address.trim())}>{t("Save")}</button>
        {channel.configured ? (
          <>
            <button type="button" className="btn" disabled={busy} onClick={() => void test()}>{t("Send test")}</button>
            <button type="button" className="btn" disabled={busy} onClick={() => void save("")}>{t("Remove")}</button>
          </>
        ) : null}
      </div>
    </form>
  );
}

/** A user's own notifications; nothing until an administrator allows them. */
export function PersonalNotifications() {
  const [channels, setChannels] = useState<Channels | null>(null);
  useEffect(() => {
    let current = true;
    api.personalNotifications().then((value) => { if (current) setChannels(value); }).catch(() => undefined);
    return () => { current = false; };
  }, []);
  if (!channels?.enabled) return null;
  return (
    <section aria-labelledby="personal-notifications">
      <h2 id="personal-notifications">{t("Notifications")}</h2>
      <p className="muted small">{t("A message holds the title and the answer to your request. It passes through the service you choose.")}</p>
      <div className="personal-channels">
        {channels.channels.map((channel) => (
          <ChannelForm key={channel.channel} channel={channel} server={channels.ntfy_server ?? ""} onSaved={setChannels} />
        ))}
      </div>
    </section>
  );
}
