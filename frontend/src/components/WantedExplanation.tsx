import { useEffect, useState } from "react";
import { api } from "../api";
import { Modal, Spinner, formatDate, humanize, seriesPath } from "../components";
import type { WantedRecovery } from "../types";
import type { AcquisitionPreview } from "../operationTypes";
import { AcquisitionChoices } from "./AcquisitionChoices";
import { t } from "../i18n";

export function WantedExplanation({ mangaId, title, item, recovery, blockReason, busy, onClose, onSearch, onInteractive }: {
  mangaId: string;
  title: string;
  item: string;
  recovery?: WantedRecovery;
  blockReason?: string | null;
  busy: boolean;
  onClose: () => void;
  onSearch: () => void;
  onInteractive?: () => void;
}) {
  const [preview, setPreview] = useState<AcquisitionPreview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    void api.previewAcquisition(mangaId, undefined, controller.signal)
      .then((next) => { if (!controller.signal.aborted) setPreview(next); })
      .catch((caught: unknown) => { if (!controller.signal.aborted) setError(String(caught)); });
    return () => controller.abort();
  }, [mangaId, attempt]);
  return <Modal keepsInput={false} title={t("Why still wanted?")} onClose={onClose} wide footer={<>
    <button type="button" className="btn" onClick={onClose}>{t("Close")}</button>
    {onInteractive ? <button type="button" className="btn" disabled={busy} onClick={onInteractive}>{t("Inspect search results")}</button> : null}
    <button type="button" className="btn btn-primary" disabled={busy} onClick={onSearch}>{t("Search now")}</button>
  </>}>
    <h3>{title} · {item}</h3>
    <p>{recovery?.summary ?? t("No recovery evidence has been recorded yet.")}</p>
    {blockReason ? <p className="banner banner-warn">{blockReason}</p> : null}
    <p>{recovery?.actionable_reason ?? t("Inspect the recorded evidence or run a search. A missing result does not prove that the work is permanently unavailable.")}</p>
    <p>{t("Last checked: {date}", { date: recovery?.checked_at ? formatDate(recovery.checked_at) : t("No recorded check") })}</p>
    {recovery?.next_eligible_at ? <p>{t("Eligible again after {date}. This is the cooldown deadline, not a guaranteed download or search time.", { date: formatDate(recovery.next_eligible_at) })}</p> : <p className="muted">{t("No per-item cooldown deadline is currently available. The Wanted header shows the next global recovery cycle.")}</p>}
    {recovery?.channels.length ? <div className="data-table-frame"><table className="table responsive-list-table">
      <thead><tr><th>{t("Channel")}</th><th>{t("Outcome")}</th><th>{t("Checked")}</th><th>{t("Evidence & next action")}</th></tr></thead>
      <tbody>{recovery.channels.map((channel, index) => <tr key={`${channel.channel}:${index}`}>
        <td data-label={t("Channel")}>{humanize(channel.channel)}</td><td data-label={t("Outcome")}>{humanize(channel.outcome)}</td>
        <td data-label={t("Checked")}>{channel.checked_at || channel.at ? formatDate(channel.checked_at ?? channel.at) : t("Not recorded")}</td>
        <td data-label={t("Evidence & next action")}><p>{channel.detail || t("No additional detail was recorded.")}</p>{channel.actionable_reason ? <p>{channel.actionable_reason}</p> : null}{channel.next_eligible_at ? <p>{t("Eligible after")} {formatDate(channel.next_eligible_at)}</p> : null}</td>
      </tr>)}</tbody>
    </table></div> : null}
    <h3>{t("Candidate decisions for this series")}</h3>
    <p className="muted">{t("Read-only preview using the saved acquisition policy; it does not queue or replace files.")}</p>
    {error ? <p className="banner banner-danger" role="alert">{error} <button type="button" className="btn" onClick={() => setAttempt((value) => value + 1)}>{t("Retry candidate preview")}</button></p> : null}
    {preview ? <AcquisitionChoices preview={preview} /> : !error ? <Spinner /> : null}
    <p><a href={seriesPath(mangaId)}>{t("Open series")}</a> · <a href="#/settings?tab=sources">{t("Acquisition settings")}</a></p>
  </Modal>;
}
