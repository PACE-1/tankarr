import { lazy, Suspense, useCallback, useEffect, useState } from "react";
import App from "./App";
import { api } from "./api";
import { Logo, Spinner } from "./components";
import { RouteErrorBoundary } from "./components/RouteErrorBoundary";
import type { AuthStatus } from "./types";
import { t } from "./i18n";

const LoginPage = lazy(() => import("./pages/LoginPage"));
const RequesterApp = lazy(() => import("./RequesterApp"));

export default function AuthGate() {
  const [status, setStatus] = useState<AuthStatus | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      setStatus(await api.authStatus());
      setError(null);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    }
  }, []);

  useEffect(() => {
    void refresh();
    const authenticationRequired = () => {
      setStatus((current) =>
        current ? { ...current, authenticated: false, username: null } : current,
      );
    };
    window.addEventListener("tankarr:authentication-required", authenticationRequired);
    return () =>
      window.removeEventListener("tankarr:authentication-required", authenticationRequired);
  }, [refresh]);

  const logout = async () => {
    await api.logout();
    await refresh();
  };

  if (!status) {
    return (
      <main className="login-page">
        <section className="login-card login-loading">
          <div className="login-brand">
            <Logo size={54} />
            <h1>tankarr</h1>
          </div>
          <p className={error ? "login-error" : "muted"}>
            {error ?? t("Loading…")}
          </p>
          {error ? (
            <button type="button" className="btn btn-primary" onClick={() => void refresh()}>
              {t("Retry")}
            </button>
          ) : null}
        </section>
      </main>
    );
  }

  if (status.configured && status.method === "forms" && !status.authenticated) {
    return (
      <RouteErrorBoundary>
        <Suspense fallback={<Spinner />}>
          <LoginPage
            onAuthenticated={(next) => setStatus((current) => ({ ...current, ...next }))}
            oidcLoginUrl={status.oidc_login_url ?? null}
            localLoginEnabled={status.local_login_enabled !== false}
          />
        </Suspense>
      </RouteErrorBoundary>
    );
  }

  if (status.configured && status.method === "external" && !status.authenticated) {
    return (
      <main className="login-page">
        <section className="login-card">
          <div className="login-brand">
            <Logo size={54} />
            <h1>tankarr</h1>
          </div>
          <p className="muted">
            {t("Sign in through your reverse proxy. Tankarr only accepts requests that arrive from its trusted proxies, and this one did not.")}
          </p>
          <button type="button" className="btn btn-primary" onClick={() => void refresh()}>
            {t("Retry")}
          </button>
        </section>
      </main>
    );
  }

  if (status.role === "requester") {
    return (
      <RouteErrorBoundary>
        <Suspense fallback={<Spinner />}>
          <RequesterApp authentication={status} onLogout={logout} />
        </Suspense>
      </RouteErrorBoundary>
    );
  }
  return <App authentication={status} onLogout={logout} />;
}
