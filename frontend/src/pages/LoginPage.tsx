import { FormEvent, useEffect, useState } from "react";
import { api } from "../api";
import { Logo } from "../components";
import type { AuthStatus } from "../types";
import { t } from "../i18n";

// The server sends a browser back here when the identity provider's answer was refused.
const providerRefused = () => new URLSearchParams(window.location.search).get("signin") === "failed";

export default function LoginPage({
  onAuthenticated,
  oidcLoginUrl = null,
  localLoginEnabled = true,
}: {
  onAuthenticated: (status: AuthStatus) => void;
  oidcLoginUrl?: string | null;
  localLoginEnabled?: boolean;
}) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [rememberMe, setRememberMe] = useState(true);
  const [error, setError] = useState<string | null>(() =>
    providerRefused() ? t("The sign-in did not work. Try again, or ask your administrator.") : null,
  );
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    // Said once: not again after a reload.
    if (providerRefused()) window.history.replaceState(window.history.state, "", window.location.pathname);
  }, []);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      onAuthenticated(await api.login(username, password, rememberMe));
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : String(caught);
      setError(message || t("Login failed"));
      setPassword("");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <main className="login-page">
      <section className="login-card" aria-labelledby="login-title">
        <div className="login-brand">
          <Logo size={54} />
          <h1 id="login-title">tankarr</h1>
        </div>
        {error ? (
          <div className="login-error" role="alert">
            {error}
          </div>
        ) : null}
        {oidcLoginUrl ? <a className="btn btn-primary login-submit" href={oidcLoginUrl}>{t("Sign in with OpenID Connect")}</a> : null}
        {localLoginEnabled ? (
          <form onSubmit={(event) => void submit(event)}>
            <div className="form-row">
              <label htmlFor="login-username">{t("Username")}</label>
              <input
                id="login-username"
                className="input"
                type="text"
                value={username}
                autoComplete="username"
                autoCapitalize="none"
                autoFocus
                required
                onChange={(event) => setUsername(event.target.value)}
              />
            </div>
            <div className="form-row">
              <label htmlFor="login-password">{t("Password")}</label>
              <input
                id="login-password"
                className="input"
                type="password"
                value={password}
                autoComplete="current-password"
                required
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>
            <label className="login-remember">
              <input
                type="checkbox"
                checked={rememberMe}
                onChange={(event) => setRememberMe(event.target.checked)}
              />
              <span>{t("Remember me")}</span>
            </label>
            <button className="btn btn-primary login-submit" type="submit" disabled={submitting}>
              {submitting ? t("Signing in…") : t("Log In")}
            </button>
          </form>
        ) : null}
      </section>
    </main>
  );
}
