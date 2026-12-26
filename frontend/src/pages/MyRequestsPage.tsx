import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Cover, EmptyState, Icon, Spinner, StatusPill, formatDate, seriesPath, useAppActions } from "../components";
import { LoadError } from "../components/LoadError";
import { PersonalNotifications } from "../components/PersonalNotifications";
import { ReadingListPanel } from "../components/ReadingListPanel";
import { RequestQuota } from "../components/RequestQuota";
import { describeWish, requestStateLabel } from "../requestText";
import type { TitleRequest } from "../types";
import { t } from "../i18n";

export default function MyRequestsPage() {
  const { notify } = useAppActions();
  const [requests, setRequests] = useState<TitleRequest[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState<number | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setRequests((await api.myRequests()).requests);
      setError(null);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const withdraw = async (request: TitleRequest) => {
    setBusy(request.id);
    try {
      await api.withdrawRequest(request.id);
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
    }
    await load();
    setBusy(null);
  };

  return (
    <div className="page">
      <h1 className="page-title">{t("My requests")}</h1>
      <RequestQuota key={requests?.length} />
      {error ? <LoadError message={error} retryLabel={t("Retry")} retry={() => void load()} loading={loading} hasData={requests !== null} /> : null}
      {requests === null ? (error ? null : <Spinner />) : requests.length === 0 ? (
        <EmptyState icon="bookmark" title={t("No requests yet")} hint={<a href="#/add">{t("Find a title to request.")}</a>} />
      ) : (
        <ul className="request-list" aria-label={t("My requests")}>
          {requests.map((request) => {
            const state = requestStateLabel(request.state);
            return (
              <li key={request.id} className="panel request-row">
                <Cover url={request.cover_url} title="" className="table-cover" />
                <div className="request-text">
                  <strong>{request.title}</strong> <StatusPill kind={state.kind}>{state.label}</StatusPill>
                  <div className="muted small">{describeWish(request)} · {formatDate(request.created_at)}</div>
                  {request.note ? <p className="small">{t("Your note: {note}", { note: request.note })}</p> : null}
                  {request.reason ? <p className="small">{t("Answer: {reason}", { reason: request.reason })}</p> : null}
                  {request.removed ? <p className="small">{t("The series is no longer in the library. You can request it again.")}</p> : null}
                </div>
                <div className="request-actions">
                  {request.library_manga_id ? (
                    <a className="btn btn-small" href={seriesPath(request.library_manga_id)} aria-label={t("Open {title}", { title: request.title })}>
                      <Icon name="library" size={14} /> {t("Open")}
                    </a>
                  ) : null}
                  {request.open ? (
                    <button type="button" className="btn btn-small" disabled={busy === request.id} aria-label={t("Withdraw the request for {title}", { title: request.title })} onClick={() => void withdraw(request)}>
                      {t("Withdraw")}
                    </button>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>
      )}
      <ReadingListPanel />
      <PersonalNotifications />
    </div>
  );
}
