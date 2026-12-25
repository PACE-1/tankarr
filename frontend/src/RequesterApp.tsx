import { lazy, Suspense, useCallback, useMemo, useRef, useState } from "react";
import { LibrarySearch } from "./App";
import { AppActionsContext, AppContext, Icon, Logo, Spinner, Toast, useHashRoute } from "./components";
import type { IconName, Route } from "./components";
import { RouteErrorBoundary } from "./components/RouteErrorBoundary";
import { t } from "./i18n";
import type { AuthStatus } from "./types";

const AppKeys = lazy(() => import("./components/AppKeys"));
const BookmarksPage = lazy(() => import("./pages/BookmarksPage"));
const LibraryPage = lazy(() => import("./pages/LibraryPage"));
const ReaderPage = lazy(() => import("./pages/ReaderPage"));
const RequesterSeriesPage = lazy(() => import("./pages/RequesterSeriesPage"));

const nothing = () => Promise.resolve();

function page(route: Route) {
  switch (route.page) {
    case "series":
      return <RequesterSeriesPage key={route.id} id={route.id} />;
    case "reader":
      return <ReaderPage key={route.id} id={route.id} initialPage={route.initialPage} />;
    case "bookmarks":
      return <BookmarksPage />;
    case "keys":
      return <div className="page"><h1 className="page-title">{t("App keys")}</h1><AppKeys /></div>;
    default:
      return <LibraryPage manage={false} />;
  }
}

/** The interface of a requester: look, read, keep a place. The server refuses
 * everything else, so this shell asks for nothing else. */
export default function RequesterApp({ authentication, onLogout }: {
  authentication: AuthStatus;
  onLogout: () => Promise<void>;
}) {
  const route = useHashRoute();
  const [toasts, setToasts] = useState<Toast[]>([]);
  const toastId = useRef(0);
  const notify = useCallback((kind: Toast["kind"], text: string) => {
    const id = ++toastId.current;
    setToasts((current) => [...current, { id, kind, text }]);
    window.setTimeout(() => setToasts((current) => current.filter((toast) => toast.id !== id)), 6000);
  }, []);
  const state = useMemo(() => ({ health: null, refreshJobs: nothing, refreshHealth: nothing, notify }), [notify]);
  const links: { path: string; label: string; icon: IconName; active: boolean }[] = [
    { path: "#/", label: t("Comics"), icon: "comics", active: route.page !== "bookmarks" && route.page !== "keys" },
    { path: "#/bookmarks", label: t("Bookmarks"), icon: "bookmark", active: route.page === "bookmarks" },
    { path: "#/keys", label: t("App keys"), icon: "settings", active: route.page === "keys" },
  ];
  const signedInHere = authentication.configured && authentication.method === "forms";

  return (
    <AppContext.Provider value={state}>
      <div className={`app${route.page === "reader" ? " reader-mode" : ""}`}>
        <aside className="sidebar">
          <a className="sidebar-brand" href="#/">
            <Logo />
            <span className="brand-name">tankarr</span>
          </a>
          <nav className="sidebar-nav" aria-label={t("Main navigation")}>
            {links.map((item) => (
              <a key={item.path} className={`nav-item${item.active ? " active" : ""}`} href={item.path}>
                <Icon name={item.icon} />
                <span>{item.label}</span>
              </a>
            ))}
          </nav>
          <div className="sidebar-footer">
            <div className="sidebar-runtime">
              <span className="sidebar-user">{authentication.username}</span>
            </div>
            {signedInHere ? (
              <button type="button" className="sidebar-logout" title={t("Log out")} aria-label={t("Log out")} onClick={() => void onLogout()}>
                <Icon name="logout" size={15} />
              </button>
            ) : null}
          </div>
        </aside>

        <div className="main">
          <header className="topbar">
            {/* The sidebar is hidden on a phone, and three links need no menu. */}
            {links.map((item) => (
              <a key={item.path} href={item.path} className="btn btn-ghost btn-icon mobile-navigation-toggle" aria-label={item.label}>
                <Icon name={item.icon} />
              </a>
            ))}
            <LibrarySearch />
            {signedInHere ? (
              <button type="button" className="btn btn-ghost btn-icon mobile-navigation-toggle" aria-label={t("Log out")} onClick={() => void onLogout()}>
                <Icon name="logout" />
              </button>
            ) : null}
          </header>
          <main className="content">
            <AppActionsContext.Provider value={state}>
              <RouteErrorBoundary key={JSON.stringify(route)}>
                <Suspense fallback={<div className="page"><Spinner /></div>}>{page(route)}</Suspense>
              </RouteErrorBoundary>
            </AppActionsContext.Provider>
          </main>
        </div>

        <div className="toast-stack">
          {toasts.map((toast) => (
            <div key={toast.id} className={`toast toast-${toast.kind}`}>
              <Icon name={toast.kind === "success" ? "check" : toast.kind === "error" ? "alert" : "activity"} />
              <span>{toast.text}</span>
            </div>
          ))}
        </div>
      </div>
    </AppContext.Provider>
  );
}
