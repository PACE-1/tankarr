import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Cover, EmptyState, LANGUAGES, Modal, Spinner, StatusPill, formatDate, seriesPath, titlePath, useApp } from "../components";
import { LoadError } from "../components/LoadError";
import { describeWish, requestStateLabel } from "../requestText";
import type { MangaSummary, RequestGroup, RequestQueue } from "../types";
import { t } from "../i18n";
import { AddModal } from "./AddPage";

function person(username: string) {
  return username || t("First administrator");
}

function DeclineDialog({ group, onClose, onDone }: { group: RequestGroup; onClose: () => void; onDone: () => void }) {
  const { notify } = useApp();
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const decline = async () => {
    setBusy(true);
    try {
      await api.declineRequests(group.external_id, group.requests.map((request) => request.id), reason);
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
    }
    onDone();
  };
  return (
    <Modal
      title={t("Decline {title}", { title: group.title })}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>{t("Cancel")}</button>
          <button type="button" className="btn btn-danger" disabled={busy} onClick={() => void decline()}>{t("Decline")}</button>
        </>
      }
    >
      <div className="form-row">
        <label htmlFor="decline-reason">{t("Reason (optional; shown to the requester)")}</label>
        <textarea id="decline-reason" className="input" rows={3} maxLength={500} value={reason} onChange={(event) => setReason(event.target.value)} />
      </div>
    </Modal>
  );
}

/** The administrator's queue: one entry per title, however many asked. */
export default function RequestsPage() {
  const { health, refreshHealth } = useApp();
  const [queue, setQueue] = useState<RequestQueue | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [approving, setApproving] = useState<RequestGroup | null>(null);
  const [declining, setDeclining] = useState<RequestGroup | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setQueue(await api.requestQueue());
      setError(null);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const answered = async () => {
    setApproving(null);
    setDeclining(null);
    await Promise.all([load(), refreshHealth()]);
  };
  const enabled = health?.search_languages?.length ? health.search_languages : ["en"];

  return (
    <div className="page">
      <h1 className="page-title">{t("Requests")}</h1>
      {error ? <LoadError message={error} retryLabel={t("Retry")} retry={() => void load()} loading={loading} hasData={queue !== null} /> : null}
      {queue === null ? (error ? null : <Spinner />) : (
        <>
          {queue.open.length === 0 ? (
            <EmptyState icon="library" title={t("No open requests")} />
          ) : (
            <ul className="request-list" aria-label={t("Open requests")}>
              {queue.open.map((group) => (
                <li key={group.external_id} className="panel request-row">
                  <Cover url={group.cover_url} title="" className="table-cover" />
                  <div className="request-text">
                    <strong>
                      {health?.discovery_enabled ? <a href={titlePath(group.title_id)}>{group.title}</a> : group.title}
                    </strong>
                    <div className="muted small">
                      {[group.work_type, group.year, group.authors.join(", ")].filter(Boolean).join(" · ")}
                    </div>
                    {group.library_manga_id ? (
                      <a className="small" href={seriesPath(group.library_manga_id)}>{t("In the library; this asks for more of it.")}</a>
                    ) : null}
                    <ul className="request-people">
                      {group.requests.map((request) => (
                        <li key={request.id}>
                          <strong>{person(request.username)}</strong>
                          <span className="muted small"> {describeWish(request)} · {formatDate(request.created_at)}</span>
                          {request.state === "failed" ? <> <StatusPill kind="danger">{t("Failed")}</StatusPill></> : null}
                          {request.note ? <div className="small request-note">{request.note}</div> : null}
                        </li>
                      ))}
                    </ul>
                  </div>
                  <div className="request-actions">
                    <button type="button" className="btn btn-small btn-primary" aria-label={t("Approve {title}", { title: group.title })} onClick={() => setApproving(group)}>{t("Approve")}</button>
                    <button type="button" className="btn btn-small" aria-label={t("Decline {title}", { title: group.title })} onClick={() => setDeclining(group)}>{t("Decline")}</button>
                  </div>
                </li>
              ))}
            </ul>
          )}
          {queue.answered.length ? (
            <section className="panel">
              <h2>{t("Answered")}</h2>
              <ul className="request-people">
                {queue.answered.map((request) => {
                  const state = requestStateLabel(request.state);
                  return (
                    <li key={request.id}>
                      {request.library_manga_id ? <a href={seriesPath(request.library_manga_id)}>{request.title}</a> : request.title}{" "}
                      <StatusPill kind={state.kind}>{state.label}</StatusPill>
                      <span className="muted small"> {person(request.username)} · {describeWish(request)}</span>
                      {request.reason ? <div className="muted small">{request.reason}</div> : null}
                    </li>
                  );
                })}
              </ul>
            </section>
          ) : null}
        </>
      )}
      {approving ? (
        <AddModal
          work={{ ...approving, id: approving.title_id } as unknown as MangaSummary}
          approval={approving}
          initialLanguage={approving.requests[0].language}
          languageOptions={LANGUAGES.filter(([code]) => enabled.includes(code))}
          onClose={() => setApproving(null)}
          onAdded={answered}
        />
      ) : null}
      {declining ? <DeclineDialog group={declining} onClose={() => setDeclining(null)} onDone={() => void answered()} /> : null}
    </div>
  );
}
