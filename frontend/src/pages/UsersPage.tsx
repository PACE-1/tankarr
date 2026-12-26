import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import { api } from "../api";
import { Icon, Spinner, formatDate, useAppActions } from "../components";
import { LoadError } from "../components/LoadError";
import type { RequestRule, User, UserChange, UserList, UserRole } from "../types";
import { t } from "../i18n";

function RoleSelect({ value, disabled, onChange }: { value: UserRole; disabled?: boolean; onChange: (role: UserRole) => void }) {
  return (
    <label>
      {t("Role")}
      <select className="input" value={value} disabled={disabled} onChange={(event) => onChange(event.target.value as UserRole)}>
        <option value="requester">{t("Requester")}</option>
        <option value="admin">{t("Administrator")}</option>
      </select>
    </label>
  );
}

function limitLabel(limit: string) {
  if (limit === "safe") return t("For everyone");
  if (limit === "suggestive") return t("Up to suggestive");
  if (limit === "erotica") return t("Up to erotica");
  return limit;
}

/** Only for requesters: an administrator sees everything. */
function LimitSelect({ value, limits, disabled, onChange }: {
  value: string | null; limits: string[]; disabled?: boolean; onChange: (limit: string | null) => void;
}) {
  return (
    <label>
      {t("Content limit")}
      <select className="input" value={value ?? ""} disabled={disabled} onChange={(event) => onChange(event.target.value || null)}>
        <option value="">{t("No limit")}</option>
        {limits.map((limit) => <option key={limit} value={limit}>{limitLabel(limit)}</option>)}
      </select>
    </label>
  );
}

/** How much a requester may ask for, and whether somebody has to approve it. */
function RuleForm({ rule, busy, onSave }: { rule: RequestRule; busy: boolean; onSave: (rule: RequestRule) => void }) {
  const [quota, setQuota] = useState(rule.quota === null ? "" : String(rule.quota));
  const [unit, setUnit] = useState(rule.quota_unit);
  const [days, setDays] = useState(String(rule.quota_days));
  const [trusted, setTrusted] = useState(rule.auto_approve);
  return (
    <form
      className="user-rule"
      onSubmit={(event) => {
        event.preventDefault();
        onSave({ quota: quota === "" ? null : Number(quota), quota_unit: unit, quota_days: Number(days), auto_approve: trusted });
      }}
    >
      <div className="user-fields">
        <label>
          {t("Request limit (empty: none)")}
          <input className="input" type="number" min={0} max={100000} step={1} value={quota} onChange={(event) => setQuota(event.target.value)} />
        </label>
        <label>
          {t("Counted in")}
          <select className="input" value={unit} onChange={(event) => setUnit(event.target.value as RequestRule["quota_unit"])}>
            <option value="titles">{t("Titles")}</option>
            <option value="volumes">{t("Volumes")}</option>
          </select>
        </label>
        <label>
          {t("Within days")}
          <input className="input" type="number" min={1} max={365} step={1} required value={days} onChange={(event) => setDays(event.target.value)} />
        </label>
      </div>
      <div className="user-actions">
        <label className="setting-toggle">
          <input type="checkbox" checked={trusted} onChange={(event) => setTrusted(event.target.checked)} />
          <span>{t("Approve requests automatically")}</span>
        </label>
        <button type="submit" className="btn" disabled={busy}>{t("Save request rules")}</button>
      </div>
      {trusted && quota === "" ? <p className="muted small" role="status">{t("Without a request limit, everything this user asks for is added at once, also from an AniList list.")}</p> : null}
    </form>
  );
}

function UserCard({ user, rule, self, limits, onChanged }: {
  user: User; rule?: RequestRule; self: boolean; limits: string[]; onChanged: () => Promise<void>;
}) {
  const { notify } = useAppActions();
  const [busy, setBusy] = useState(false);
  const [password, setPassword] = useState("");
  // Without a login, or with one from elsewhere, the first administrator has no name.
  const name = user.username || t("First administrator");
  const fixed = self || user.kind === "owner";

  const run = async (action: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try {
      await action();
      notify("success", done);
      await onChanged();
      return true;
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
      return false;
    } finally {
      setBusy(false);
    }
  };
  const change = (next: UserChange) => run(() => api.updateUser(user.id, next), t("User saved"));

  return (
    <article className="panel user-card" aria-label={name}>
      <div className="user-card-name">
        <strong>{name}</strong>
        <span className="muted small">
          {user.kind === "owner" ? (user.username ? t("First administrator") : t("No login set")) : user.kind === "oidc" ? t("Signs in with OpenID Connect") : t("Signs in with a password")}
          {" · "}
          {user.last_login_at ? t("Last sign-in {date}", { date: formatDate(user.last_login_at) }) : t("Not signed in yet")}
        </span>
      </div>
      {fixed ? (
        <p className="muted small">
          {user.kind === "owner"
            ? t("This is the login under Settings → Security. It always stays an administrator.")
            : t("This is your own account. Another administrator can change it.")}
        </p>
      ) : (
        <>
          <div className="user-fields">
            <RoleSelect value={user.role} disabled={busy || user.role_managed} onChange={(role) => void change({ role })} />
            {user.role === "requester" ? (
              <LimitSelect value={user.content_limit} limits={limits} disabled={busy} onChange={(content_limit) => void change({ content_limit })} />
            ) : null}
            {user.kind === "local" ? (
              <form
                onSubmit={(event) => {
                  event.preventDefault();
                  void change({ password }).then((saved) => { if (saved) setPassword(""); });
                }}
              >
                <label>
                  {t("New password")}
                  <input className="input" type="password" autoComplete="new-password" minLength={8} required value={password} onChange={(event) => setPassword(event.target.value)} />
                </label>
                <button type="submit" className="btn" disabled={busy || password.length < 8}>{t("Set password")}</button>
                <p className="muted small">{t("Signs this user out and deletes their app keys.")}</p>
              </form>
            ) : null}
          </div>
          {rule ? <RuleForm rule={rule} busy={busy} onSave={(next) => void run(() => api.setRequestRule(user.id, next), t("User saved"))} /> : null}
          {user.role_managed ? <p className="muted small">{t("The groups of the identity provider set this role.")}</p> : null}
          <div className="user-actions">
            <button type="button" className="btn" disabled={busy} onClick={() => void change({ disabled: !user.disabled })}>
              {user.disabled ? t("Allow sign-in") : t("Block sign-in")}
            </button>
            <button
              type="button"
              className="btn btn-danger"
              disabled={busy}
              onClick={() => {
                const question = [
                  t("Delete {name}? Their bookmarks, reading settings and app keys are deleted too.", { name: user.username }),
                  user.kind === "oidc" ? t("The identity provider may still let them in. Then they get a new account without a content limit or request limit. To keep them out, block the sign-in instead.") : null,
                  t("If they connected AniList, Tankarr forgets that connection, but it stays valid at AniList until they remove it there."),
                ].filter(Boolean).join("\n\n");
                if (window.confirm(question)) {
                  void run(() => api.deleteUser(user.id), t("User deleted"));
                }
              }}
            >
              <Icon name="trash" /> {t("Delete")}
            </button>
            {user.disabled ? <span className="muted small">{t("Sign-in is blocked.")}</span> : null}
          </div>
        </>
      )}
    </article>
  );
}

function AddUser({ limits, onAdded }: { limits: string[]; onAdded: () => Promise<void> }) {
  const { notify } = useAppActions();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<UserRole>("requester");
  const [limit, setLimit] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    try {
      await api.createUser({ username, password, role, content_limit: role === "requester" ? limit : null });
      setUsername("");
      setPassword("");
      setRole("requester");
      setLimit(null);
      notify("success", t("User added"));
      await onAdded();
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <form className="panel user-card" onSubmit={(event) => void submit(event)}>
      <h2>{t("Add a user")}</h2>
      <div className="user-fields">
        <label>
          {t("Username")}
          <input className="input" autoComplete="off" required maxLength={200} value={username} onChange={(event) => setUsername(event.target.value)} />
        </label>
        <label>
          {t("Password")}
          <input className="input" type="password" autoComplete="new-password" required minLength={8} value={password} onChange={(event) => setPassword(event.target.value)} />
        </label>
        <RoleSelect value={role} onChange={setRole} />
        {role === "requester" ? <LimitSelect value={limit} limits={limits} onChange={setLimit} /> : null}
      </div>
      <div className="user-actions">
        <button type="submit" className="btn btn-primary" disabled={busy}><Icon name="add" /> {t("Add user")}</button>
      </div>
    </form>
  );
}

export default function UsersPage() {
  const [list, setList] = useState<UserList | null>(null);
  const [rules, setRules] = useState<Record<string, RequestRule>>({});
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [users, requests] = await Promise.all([api.users(), api.requestRules()]);
      setList(users);
      setRules(requests.rules);
      setError(null);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  return (
    <div className="page users-page">
      <div className="toolbar">
        <div className="page-heading">
          <h1 className="page-title">{t("Users")}</h1>
          <span className="muted small">{t("A requester can search, read, keep bookmarks and request titles, and cannot change the library or the settings.")}</span>
        </div>
      </div>
      {error ? <LoadError message={error} retryLabel={t("Retry users")} retry={() => void load()} loading={loading} hasData={list !== null} /> : null}
      {list?.login_skipped ? (
        <div className="banner banner-warn">
          {t("Some or all requests need no login here (no login set, local addresses let in, or sign-in by a reverse proxy). Everybody let in that way is the first administrator.")}
        </div>
      ) : null}
      {list ? (
        <>
          {list.users.map((user) => (
            <UserCard key={user.id} user={user} rule={rules[user.id]} self={user.id === list.current_user_id} limits={list.content_limits} onChanged={load} />
          ))}
          <AddUser limits={list.content_limits} onAdded={load} />
        </>
      ) : error ? null : <Spinner />}
    </div>
  );
}
