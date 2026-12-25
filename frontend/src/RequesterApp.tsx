import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "./api";
import { LibrarySearch } from "./App";
import { AppActionsContext, AppContext, Icon, Logo, Modal, Spinner, Toast, useHashRoute } from "./components";
import type { IconName, Route } from "./components";
import { LoadError } from "./components/LoadError";
import { RequestOptionsContext } from "./components/RequestDialog";
import { RouteErrorBoundary } from "./components/RouteErrorBoundary";
import { t } from "./i18n";
import type { AuthStatus, RequestOptions } from "./types";

const AppKeys = lazy(() => import("./components/AppKeys"));
const AddPage = lazy(() => import("./pages/AddPage"));
const BookmarksPage = lazy(() => import("./pages/BookmarksPage"));
const DiscoverPage = lazy(() => import("./pages/DiscoverPage"));
const LibraryPage = lazy(() => import("./pages/LibraryPage"));
const MyRequestsPage = lazy(() => import("./pages/MyRequestsPage"));
const ReaderPage = lazy(() => import("./pages/ReaderPage"));
const RequesterSeriesPage = lazy(() => import("./pages/RequesterSeriesPage"));

const TitlePage = lazy(() => import("./pages/TitlePage"));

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
    case "add":
      return <AddPage initialQuery={route.query} />;
    case "discover":
      return <DiscoverPage initialFilters={route.filters} />;
    case "title":
      return <TitlePage key={route.id} id={route.id} />;
    case "requests":
      return <MyRequestsPage />;
    default:
      return <LibraryPage manage={false} />;
  }
}

/** The interface of a requester: look, read, ask for titles. The server refuses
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
  const [options, setOptions] = useState<RequestOptions | null>(null);
  const [optionsError, setOptionsError] = useState<string | null>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const loadOptions = useCallback(async () => {
    try {
      setOptions(await api.requestOptions());
      setOptionsError(null);
    } catch (caught) {
      setOptionsError(caught instanceof Error ? caught.message : String(caught));
    }
  }, []);
  useEffect(() => { void loadOptions(); }, [loadOptions]);
  useEffect(() => { setMenuOpen(false); }, [route]);
  const links: { path: string; label: string; icon: IconName; active: boolean }[] = [
    { path: "#/", label: t("Comics"), icon: "comics", active: ["library", "series"].includes(route.page) },
    { path: "#/add", label: t("Find a title"), icon: "add", active: route.page === "add" },
    ...(options?.discovery_enabled
      ? [{ path: "#/discover", label: t("Discover"), icon: "discover" as const, active: ["discover", "title"].includes(route.page) }]
      : []),
    { path: "#/requests", label: t("My requests"), icon: "user", active: route.page === "requests" },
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
            <button type="button" className="btn btn-ghost btn-icon mobile-navigation-toggle" aria-label={t("Open navigation")} aria-haspopup="dialog" aria-expanded={menuOpen} onClick={() => setMenuOpen(true)}>
              <Icon name="menu" />
            </button>
            <LibrarySearch />
          </header>
          {menuOpen ? (
            <Modal title={t("Navigation")} className="navigation-dialog" onClose={() => setMenuOpen(false)}>
              <nav aria-label={t("Mobile navigation")}>
                {links.map((item) => (
                  <a key={item.path} href={item.path} className={`nav-item${item.active ? " active" : ""}`} aria-current={item.active ? "page" : undefined} onClick={() => setMenuOpen(false)}>
                    <Icon name={item.icon} /><span>{item.label}</span>
                  </a>
                ))}
              </nav>
              {signedInHere ? (
                <button type="button" className="btn mobile-logout" onClick={() => { setMenuOpen(false); void onLogout(); }}>
                  <Icon name="logout" /> {t("Log out")}
                </button>
              ) : null}
            </Modal>
          ) : null}
          <main className="content">
            <AppActionsContext.Provider value={state}>
              <RouteErrorBoundary key={JSON.stringify(route)}>
                {["add", "discover", "title"].includes(route.page) && !options ? (
                  // These pages offer requests, which need the options.
                  <div className="page">
                    {optionsError ? <LoadError message={optionsError} retryLabel={t("Retry")} retry={() => void loadOptions()} loading={false} /> : <Spinner />}
                  </div>
                ) : (
                  <RequestOptionsContext.Provider value={options}>
                    <Suspense fallback={<div className="page"><Spinner /></div>}>{page(route)}</Suspense>
                  </RequestOptionsContext.Provider>
                )}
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
