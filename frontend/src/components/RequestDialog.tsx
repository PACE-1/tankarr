import { createContext, useContext, useState } from "react";
import { api } from "../api";
import { Icon, languageName, LANGUAGES, Modal, Spinner, useAppActions } from "../components";
import { RequestQuota } from "./RequestQuota";
import { isComicTitle, parseVolumes } from "../requestText";
import type { DiscoverTitle, RequestOptions, RequestScope, TitleRequest } from "../types";
import { msg, t } from "../i18n";

/** What a requester may choose from; null in the administrator's interface. */
export const RequestOptionsContext = createContext<RequestOptions | null>(null);
export const useRequestOptions = () => useContext(RequestOptionsContext);

const SCOPES: { value: RequestScope; title: string; description: string }[] = [
  { value: "all", title: msg("Whole series"), description: msg("Everything there is, and what comes later.") },
  { value: "volumes", title: msg("Single volumes"), description: msg("Only the volumes you name.") },
  { value: "future", title: msg("New releases only"), description: msg("Only what is released from now on.") },
];

export function VolumesInput({ id, value, onChange, count }: {
  id: string; value: string; onChange: (value: string) => void; count?: number | null;
}) {
  const wrong = value.trim() !== "" && parseVolumes(value) === null;
  return (
    <>
      <input
        id={id}
        className="input"
        value={value}
        placeholder="1-3, 7"
        aria-invalid={wrong}
        aria-describedby={`${id}-hint`}
        onChange={(event) => onChange(event.target.value)}
      />
      <p id={`${id}-hint`} className="muted small">
        {wrong
          ? t("Write volume numbers such as 1-3, 7.")
          : count
            ? t("For example 1-3, 7. The catalogue knows {count} volumes.", { count })
            : t("For example 1-3, 7.")}
      </p>
    </>
  );
}

/** Indexers and archive.org only serve comics in English. */
export function ComicLanguageWarning({ language }: { language: string }) {
  return language === "en" ? null : (
    <div className="banner banner-warn">
      <Icon name="alert" /> {t("Indexers and archive.org are only searched in English. In {language}, a comic is found only when one of your own sources has it.", { language: languageName(language) })}
    </div>
  );
}

export function RequestDialog({ work, options, onClose, onRequested }: {
  /** ``collected``: the items of a comic run are books, not issues. */
  work: DiscoverTitle & { collected?: boolean };
  options: RequestOptions;
  onClose: () => void;
  onRequested: (request: TitleRequest) => void;
}) {
  const { notify } = useAppActions();
  const comic = isComicTitle(work.id);
  const [scope, setScope] = useState<RequestScope>("all");
  const [volumes, setVolumes] = useState("");
  const [language, setLanguage] = useState(options.default_language);
  const [note, setNote] = useState("");
  const [saving, setSaving] = useState(false);
  const chosen = scope === "volumes" ? parseVolumes(volumes) : [];
  // Nothing left of the limit: the server would refuse the request.
  const spent = (options.quota?.left ?? 1) <= 0;
  const ready = !spent && (scope !== "volumes" || Boolean(chosen?.length));

  const send = async () => {
    setSaving(true);
    try {
      const request = await api.createRequest({ title_id: work.id, scope, volumes: chosen ?? [], language, note, ...(comic && work.content_rating ? { adult: true } : {}) });
      notify("success", request.state === "approved" || request.state === "following"
        ? t("{title} is already on its way.", { title: work.title })
        : t("{title} requested.", { title: work.title }));
      onRequested(request);
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
      setSaving(false);
    }
  };

  return (
    <Modal
      title={t("Request {title}", { title: work.title })}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>{t("Cancel")}</button>
          <button type="button" className="btn btn-primary" disabled={saving || !ready} aria-busy={saving} onClick={() => void send()}>
            {saving ? <Spinner /> : <Icon name="add" />} {t("Send request")}
          </button>
        </>
      }
    >
      {comic ? <p>{work.collected ? t("You ask for every book of this edition.") : t("You ask for every issue of this run.")}</p> : <div className="form-row">
        <div className="option-cards" role="group" aria-label={t("What would you like?")}>
          {SCOPES.map((option) => (
            <button
              key={option.value}
              type="button"
              className={`option-card ${scope === option.value ? "selected" : ""}`}
              aria-pressed={scope === option.value}
              onClick={() => setScope(option.value)}
            >
              <strong>{t(option.title)}</strong>
              <span>{t(option.description)}</span>
            </button>
          ))}
        </div>
      </div>}
      {scope === "volumes" ? (
        <div className="form-row">
          <label htmlFor="request-volumes">{t("Volumes")}</label>
          <VolumesInput id="request-volumes" value={volumes} onChange={setVolumes} count={work.volume_count} />
        </div>
      ) : null}
      {options.languages.length > 1 ? (
        <div className="form-row">
          <label htmlFor="request-language">{t("Reading language")}</label>
          <select id="request-language" className="input" value={language} onChange={(event) => setLanguage(event.target.value)}>
            {LANGUAGES.filter(([code]) => options.languages.includes(code)).map(([code, label]) => <option key={code} value={code}>{t(label)}</option>)}
          </select>
        </div>
      ) : null}
      {comic ? <ComicLanguageWarning language={language} /> : null}
      <div className="form-row">
        <label htmlFor="request-note">{t("Note for the administrator (optional)")}</label>
        <textarea id="request-note" className="input" rows={2} maxLength={500} value={note} onChange={(event) => setNote(event.target.value)} />
      </div>
      <RequestQuota />
    </Modal>
  );
}
