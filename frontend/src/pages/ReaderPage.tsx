import { useCallback, useEffect, useRef, useState } from "react";
import { anilistApi } from "../anilistApi";
import { api } from "../api";
import { Icon, Spinner, navigate } from "../components";
import { serverUrl } from "../serverUrl";
import type { ReaderBook } from "../types";
import { t } from "../i18n";

function pageUrl(id: string, index: number, version?: string): string {
  const path = serverUrl(`/api/reader/books/${encodeURIComponent(id)}/pages/${index}`);
  return version ? `${path}?v=${encodeURIComponent(version)}` : path;
}

function saveDataEnabled(): boolean {
  return (navigator as Navigator & { connection?: { saveData?: boolean } }).connection?.saveData === true;
}

function BackgroundPagePreload({ id, version, pageCount, page, ready }: {
  id: string; version?: string; pageCount: number; page: number; ready: boolean;
}) {
  const warmedPages = useRef<Set<number>>(new Set());
  const [visible, setVisible] = useState(() => document.visibilityState !== "hidden");

  useEffect(() => {
    const update = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", update);
    return () => document.removeEventListener("visibilitychange", update);
  }, []);

  useEffect(() => {
    if (!ready || !visible || !pageCount) return;
    if (saveDataEnabled()) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void (async () => {
        // Nearby pages already use image preloads/eager images. Warm only a
        // small lookahead, never the rest of a volume or a wrap to its start.
        for (let index = page + 3; index < Math.min(pageCount, page + 7); index += 1) {
          if (controller.signal.aborted) return;
          if (warmedPages.current.has(index)) continue;
          try {
            const response = await fetch(pageUrl(id, index, version), {
              signal: controller.signal,
              priority: "low",
            });
            if (!response.ok) return;
            // Drain chunks into the browser cache without allocating a second
            // full-size page buffer in JavaScript.
            const reader = response.body?.getReader();
            if (reader) {
              try {
                while (!(await reader.read()).done) {
                  if (controller.signal.aborted) { await reader.cancel(); return; }
                }
              } finally { reader.releaseLock(); }
            }
            if (controller.signal.aborted) return;
            warmedPages.current.add(index);
            // Retain only a small recent set even after reading a long book.
            if (warmedPages.current.size > 32) {
              warmedPages.current.delete(warmedPages.current.values().next().value!);
            }
          } catch {
            return;
          }
        }
      })();
    }, 1000);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [id, version, page, pageCount, ready, visible]);

  return null;
}

export default function ReaderPage({ id, initialPage }: { id: string; initialPage: number | null }) {
  const [book, setBook] = useState<ReaderBook | null>(null);
  const [page, setPage] = useState(0);
  const [displayMode, setDisplayMode] = useState<"manga" | "webtoon">("manga");
  const [fitWidth, setFitWidth] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savingBookmark, setSavingBookmark] = useState(false);
  const [compactControls, setCompactControls] = useState(() =>
    window.matchMedia?.("(max-width: 720px), (pointer: coarse)").matches ?? false);
  const [toolsOpen, setToolsOpen] = useState(false);
  const [seekPage, setSeekPage] = useState<number | null>(null);
  const seeking = useRef(false);
  const stopSeekListener = useRef<() => void>(() => {});
  useEffect(() => () => stopSeekListener.current(), []);
  const pendingScrollPage = useRef<number | null>(null);
  const canvasRef = useRef<HTMLDivElement>(null);
  const preloadedPages = useRef<Map<number, HTMLImageElement>>(new Map());
  const [preloadReady, setPreloadReady] = useState(false);

  useEffect(() => {
    const query = window.matchMedia?.("(max-width: 720px), (pointer: coarse)");
    if (!query) return;
    const update = () => setCompactControls(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);

  useEffect(() => {
    let active = true;
    for (const image of preloadedPages.current.values()) image.src = "";
    preloadedPages.current.clear();
    setPreloadReady(false);
    setBook(null);
    setError(null);
    seeking.current = false;
    setSeekPage(null);
    void api.readerBook(id).then((next) => {
      if (!active) return;
      setBook(next);
      setDisplayMode(next.display_mode);
      const requested = initialPage ?? next.page_index;
      const bounded = Math.min(Math.max(requested, 0), next.page_count - 1);
      pendingScrollPage.current = bounded;
      setPage(bounded);
    }).catch((caught) => {
      if (active) setError(caught instanceof Error ? caught.message : String(caught));
    });
    return () => {
      active = false;
      for (const image of preloadedPages.current.values()) image.src = "";
      preloadedPages.current.clear();
    };
  }, [id, initialPage]);

  const preloadNearbyPages = useCallback((loadedPage: number, pageCount: number, version?: string) => {
    const preloads = preloadedPages.current;
    if (saveDataEnabled() || document.hidden) return;
    for (const index of [loadedPage + 1, loadedPage + 2, loadedPage - 1]) {
      if (index < 0 || index >= pageCount || preloads.has(index)) continue;
      const image = new Image();
      image.fetchPriority = index === loadedPage + 1 ? "high" : "low";
      image.src = pageUrl(id, index, version);
      if (index === loadedPage + 1 && image.decode) void image.decode().catch(() => {});
      preloads.set(index, image);
    }
    for (const index of preloads.keys()) {
      if (index < loadedPage - 1 || index > loadedPage + 2) {
        preloads.get(index)!.src = "";
        preloads.delete(index);
      }
    }
  }, [id]);

  const goToPage = useCallback((target: number) => {
    if (!book) return;
    const bounded = Math.min(Math.max(target, 0), book.page_count - 1);
    if (displayMode === "manga" && bounded !== page) setPreloadReady(false);
    setPage(bounded);
    if (displayMode === "webtoon") {
      pendingScrollPage.current = bounded;
      canvasRef.current?.querySelector(`[data-reader-page="${bounded}"]`)?.scrollIntoView({ block: "start" });
    }
  }, [book, displayMode, page]);

  const move = useCallback((offset: number) => goToPage(page + offset), [goToPage, page]);

  useEffect(() => {
    if (displayMode !== "webtoon" || !book || !canvasRef.current) return;
    const root = canvasRef.current;
    let frame = 0;
    const updateVisiblePage = () => {
      frame = 0;
      if (pendingScrollPage.current !== null) return;
      const line = root.getBoundingClientRect().top + Math.min(root.clientHeight * 0.25, 160);
      const images = Array.from(root.querySelectorAll<HTMLElement>("[data-reader-page]"));
      // A last image shorter than the space below the line never reaches it.
      // The two pixels absorb fractional scroll positions.
      const atBottom = root.scrollTop + root.clientHeight >= root.scrollHeight - 2;
      const visible = (atBottom ? undefined : images.find((node) => node.getBoundingClientRect().bottom > line)) ?? images.at(-1);
      if (visible) setPage(Number(visible.dataset.readerPage));
    };
    const onScroll = () => {
      if (!frame) frame = window.requestAnimationFrame(updateVisiblePage);
    };
    const onInteract = () => { pendingScrollPage.current = null; onScroll(); };
    root.addEventListener("scroll", onScroll);
    root.addEventListener("wheel", onInteract, { passive: true });
    root.addEventListener("touchstart", onInteract, { passive: true });
    root.addEventListener("pointerdown", onInteract);
    // Lazy images have unknown heights. Keep the requested page aligned while
    // they load, until the reader explicitly starts scrolling.
    pendingScrollPage.current = page;
    const initial = window.setTimeout(() => {
      root.querySelector(`[data-reader-page="${page}"]`)?.scrollIntoView({ block: "start" });
    }, 0);
    return () => {
      window.clearTimeout(initial);
      window.cancelAnimationFrame(frame);
      root.removeEventListener("scroll", onScroll);
      root.removeEventListener("wheel", onInteract);
      root.removeEventListener("touchstart", onInteract);
      root.removeEventListener("pointerdown", onInteract);
    };
  // Reconnect only when the book or mode changes; scroll events own page updates.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [book?.release_id, displayMode]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement;
      if (target.closest("input, select, textarea, button, a, [contenteditable=true]")) return;
      const nextKey = displayMode === "manga"
        ? book?.reading_direction === "ltr" ? "ArrowRight" : "ArrowLeft"
        : "ArrowDown";
      const previousKey = displayMode === "manga"
        ? book?.reading_direction === "ltr" ? "ArrowLeft" : "ArrowRight"
        : "ArrowUp";
      if (event.key === nextKey || event.key === "PageDown" || event.key === " ") {
        event.preventDefault();
        move(1);
      } else if (event.key === previousKey || event.key === "PageUp") {
        event.preventDefault();
        move(-1);
      } else if (event.key === "Home") {
        event.preventDefault();
        goToPage(0);
      } else if (event.key === "End" && book) {
        event.preventDefault();
        goToPage(book.page_count - 1);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [book, displayMode, goToPage, move]);

  // Only for a user who sends progress to AniList. A short stay on the last
  // page, so that dragging the slider past it does not count as reading.
  const lastPage = book !== null && book.release_id === id && page === book.page_count - 1 && seekPage === null;
  const sendsProgress = Boolean(book?.anilist_progress);
  useEffect(() => {
    if (!lastPage || !sendsProgress) return;
    const timer = window.setTimeout(() => { void anilistApi.finishedReaderBook(id).catch(() => undefined); }, 2000);
    return () => window.clearTimeout(timer);
  }, [id, lastPage, sendsProgress]);

  const toggleBookmark = async () => {
    if (!book || savingBookmark) return;
    setSavingBookmark(true);
    setError(null);
    try {
      const isCurrentBookmark = book.bookmarked && book.bookmark_page_index === page;
      if (isCurrentBookmark) {
        await api.clearReaderBookmark(book.manga_id);
        setBook({ ...book, bookmarked: false, bookmark_page_index: null });
      } else {
        await api.saveReaderBookmark(book.manga_id, id, page);
        setBook({ ...book, bookmarked: true, bookmark_page_index: page });
      }
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setSavingBookmark(false);
    }
  };

  const changeView = async (view: string) => {
    if (!book) return;
    setError(null);
    try {
      await api.saveReaderPreference(book.manga_id, {
        display_mode: view === "" ? null : view === "webtoon" ? "webtoon" : "manga",
        reading_direction: view === "rtl" || view === "ltr" ? view : null,
      });
      const next = await api.readerBook(id);
      setPreloadReady(false);
      setBook(next);
      setDisplayMode(next.display_mode);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    }
  };

  if (error && !book) {
    return (
      <div className="reader-error">
        <h1>{t("Unable to open this book")}</h1>
        <p>{error}</p>
        <button className="btn" type="button" onClick={() => window.history.back()}>{t("Go back")}</button>
      </div>
    );
  }
  if (!book) return <div className="reader-loading"><Spinner /></div>;

  const sliderPage = seekPage ?? page;
  const markers = book.chapter_markers ?? [];
  const active = markers.reduce((current, marker) => marker.page_index <= sliderPage ? marker.page_index : current, -1);
  const currentBookmark = book.bookmarked && book.bookmark_page_index === page;
  const verticalSlider = displayMode === "webtoon" && !compactControls;
  const savedView = book.preference?.display_mode === "webtoon"
    ? "webtoon" : book.preference?.reading_direction ?? "";
  const readingDirection = book.reading_direction ?? "rtl";
  const previousLabel = displayMode === "webtoon"
    ? t("↑ Previous")
    : readingDirection === "ltr" ? t("← Previous") : t("Previous →");
  const nextLabel = displayMode === "webtoon"
    ? t("Next ↓")
    : readingDirection === "ltr" ? t("Next →") : t("← Next");
  const bookmarkLabel = savingBookmark ? t("Saving…") : currentBookmark ? t("Remove bookmark") : t("Save bookmark");
  const bookmarkButton = (
    <button
      className={`reader-tool${currentBookmark ? " active" : ""}`}
      type="button"
      onClick={() => void toggleBookmark()}
      disabled={savingBookmark}
      aria-label={compactControls ? bookmarkLabel : undefined}
      title={compactControls ? bookmarkLabel : undefined}
      aria-pressed={currentBookmark}
    >
      <Icon name="bookmark" size={16} /> {compactControls ? null : bookmarkLabel}
    </button>
  );
  const bookmarkStatus = (
    <span className="reader-bookmark-status" role="status">
      {book.bookmarked && book.bookmark_page_index !== null
        ? t("Bookmark saved · {book} · page {page}", { book: book.book_title, page: book.bookmark_page_index + 1 })
        : t("No bookmark in this book")}
    </span>
  );
  const progressWarning = book.anilist_progress === "stopped" ? (
    <a className="warn-text small" href="#/bookmarks">{t("AniList progress has stopped. Connect again.")}</a>
  ) : null;
  const tools = (
    <>
      {book.index_revision && <ChapterEditor key={id} book={book} revision={book.index_revision} page={page} onPreview={goToPage} onSave={setBook} />}
      {markers.length > 0 && (
        <select className="reader-tool" aria-label={t("Chapters")} value={active}
          onChange={(event) => goToPage(Number(event.currentTarget.value))}>
          {active < 0 && <option value={-1} disabled>{t("Chapters")}</option>}
          {markers.map(({ number, page_index }) => (
            <option key={page_index} value={page_index}>
              {t("Chapter {number}", { number })} · p. {page_index + 1}
            </option>
          ))}
        </select>
      )}
      <button className="reader-tool" type="button" onClick={() => setFitWidth((value) => !value)} aria-pressed={fitWidth}>
        {fitWidth ? t("Fit page") : t("Fit width")}
      </button>
      <button className="reader-tool" type="button" onClick={() => {
        setPreloadReady(false);
        setDisplayMode((value) => value === "manga" ? "webtoon" : "manga");
      }}>
        {displayMode === "manga" ? t("Pages · {direction}", { direction: readingDirection.toUpperCase() }) : t("Webtoon · Vertical")}
      </button>
      <select className="reader-tool" aria-label={t("My view for this series")} value={savedView}
        onChange={(event) => void changeView(event.currentTarget.value)}>
        <option value="">{t("View: series setting")}</option>
        <option value="rtl">{t("View: right to left")}</option>
        <option value="ltr">{t("View: left to right")}</option>
        <option value="webtoon">{t("View: webtoon")}</option>
      </select>
    </>
  );
  return (
    <section className={`native-reader ${displayMode} ${displayMode === "manga" ? readingDirection : ""}`} aria-label={`${book.series_title}, ${book.book_title}`}>
      <BackgroundPagePreload key={`${id}-${book.page_version ?? ""}`} id={id} version={book.page_version} pageCount={book.page_count} page={page} ready={preloadReady} />
      <header className="reader-toolbar">
        <a href={`#/series/${encodeURIComponent(book.manga_id)}`} className="reader-back" title={t("Back to series")}>
          <span aria-hidden="true">←</span>
          <span className="reader-title"><strong>{book.series_title}</strong><small>{book.book_title}</small></span>
        </a>
        {compactControls ? (
          <>
            <span className="reader-counter">{sliderPage + 1} / {book.page_count}</span>
            {bookmarkButton}
            <span className="visually-hidden">{bookmarkStatus}</span>
            <button
              className={`reader-tool${book.anilist_progress === "stopped" ? " warn-text" : ""}`}
              type="button"
              aria-label={t("Reader settings")}
              title={t("Reader settings")}
              aria-expanded={toolsOpen}
              aria-controls="reader-tools"
              onClick={() => setToolsOpen(!toolsOpen)}
            >
              <Icon name="settings" size={16} />
            </button>
            <div id="reader-tools" className="reader-actions reader-tools-panel" hidden={!toolsOpen}>
              {tools}
              {progressWarning}
            </div>
          </>
        ) : (
          <div className="reader-actions">
            {tools}
            {bookmarkButton}
            {bookmarkStatus}
            {progressWarning}
            <span className="reader-counter">{sliderPage + 1} / {book.page_count}</span>
          </div>
        )}
      </header>

      <div ref={canvasRef} className={`reader-canvas ${displayMode} ${readingDirection}${fitWidth ? " fit-width" : ""}`}>
        {displayMode === "manga" ? (
          <>
            <button className="reader-hit reader-hit-next" type="button" aria-label={t("Next page")} disabled={page + 1 === book.page_count} onClick={() => move(1)} />
            <img
              key={`${id}-${book.page_version ?? ""}-${page}`}
              src={pageUrl(id, page, book.page_version)}
              alt={t("Page {page} of {total}", { page: page + 1, total: book.page_count })}
              fetchPriority="high"
              decoding="async"
              onLoad={() => { preloadNearbyPages(page, book.page_count, book.page_version); setPreloadReady(true); }}
              draggable={false}
            />
            <button className="reader-hit reader-hit-previous" type="button" aria-label={t("Previous page")} disabled={page === 0} onClick={() => move(-1)} />
          </>
        ) : Array.from({ length: book.page_count }, (_, index) => (
          <img
            key={`${id}-${book.page_version ?? ""}-${index}`}
            data-reader-page={index}
            onLoad={() => {
              if (Math.abs(index - page) < 2) setPreloadReady(true);
              if (pendingScrollPage.current !== null) {
                canvasRef.current?.querySelector(`[data-reader-page="${pendingScrollPage.current}"]`)?.scrollIntoView({ block: "start" });
              }
            }}
            src={pageUrl(id, index, book.page_version)}
            alt={t("Page {page} of {total}", { page: index + 1, total: book.page_count })}
            loading={Math.abs(index - page) < 2 ? "eager" : "lazy"}
            fetchPriority={Math.abs(index - page) < 2 ? "high" : "low"}
            decoding="async"
            draggable={false}
          />
        ))}
      </div>

      <footer className="reader-footer">
        <button className="btn" type="button" disabled={page === 0} onClick={() => move(-1)}>{previousLabel}</button>
        <input
          aria-label={t("Current page")}
          aria-orientation={verticalSlider ? "vertical" : "horizontal"}
          aria-valuetext={t("Page {page} of {total}", { page: sliderPage + 1, total: book.page_count })}
          dir={displayMode === "manga" ? readingDirection : "ltr"}
          style={{ writingMode: verticalSlider ? "vertical-lr" : "horizontal-tb" }}
          list={markers.length ? "reader-chapter-starts" : undefined}
          type="range"
          min={1}
          max={book.page_count}
          value={sliderPage + 1}
          onPointerDown={(event) => {
            if (!event.isPrimary || event.button !== 0) return;
            seeking.current = true;
            setSeekPage(page);
            // No setPointerCapture: once the page captures the pointer, Safari's
            // range thumb stops following it and the value falls back to 1.
            // The window hears the release wherever the pointer is.
            const input = event.currentTarget;
            stopSeekListener.current();
            const end = (release: PointerEvent) => {
              stopSeekListener.current();
              if (!seeking.current) return;
              seeking.current = false;
              if (release.type === "pointerup") goToPage(Number(input.value) - 1);
              setSeekPage(null);
            };
            window.addEventListener("pointerup", end);
            window.addEventListener("pointercancel", end);
            stopSeekListener.current = () => {
              window.removeEventListener("pointerup", end);
              window.removeEventListener("pointercancel", end);
              stopSeekListener.current = () => {};
            };
          }}
          onChange={(event) => {
            const target = Number(event.target.value) - 1;
            if (seeking.current) setSeekPage(target);
            else goToPage(target);
          }}
        />
        {markers.length > 0 && <datalist id="reader-chapter-starts">
          {markers.map(({ number, page_index }) => <option key={page_index} value={page_index + 1} label={number} />)}
        </datalist>}
        {page + 1 === book.page_count && book.next_release_id ? (
          <button className="btn btn-primary" type="button" onClick={() => navigate(`/reader/${encodeURIComponent(book.next_release_id!)}`)}>{displayMode === "webtoon" ? t("Next book ↓") : readingDirection === "ltr" ? t("Next book →") : t("← Next book")}</button>
        ) : (
          <button className="btn" type="button" disabled={page + 1 === book.page_count} onClick={() => move(1)}>{nextLabel}</button>
        )}
      </footer>
      {error ? <div className="reader-toast" role="alert">{error}</div> : null}
    </section>
  );
}

function ChapterEditor({book,revision,page,onPreview,onSave}:{
  book: ReaderBook; revision:string; page:number; onPreview:(page:number)=>void; onSave:(book:ReaderBook)=>void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const initial = book.chapter_markers?.map(m => [m.number,m.page_index] as const) ?? book.index_suggestions ?? [];
  const [text,setText] = useState(() => initial.map(([n,p]) => n+" "+(p+1)).join("\n"));
  const [single,setSingle] = useState(book.no_chapters === true);
  const [error,setError] = useState("");
  const [busy,setBusy] = useState(false);
  const sections = text.split("\n").filter(line=>line.trim()).map((line):[string,number] => {
    const m = line.trim().match(/^(.+?)\s+(\d+)$/);
    return m ? [m[1],Number(m[2])-1] : ["",-1];
  });
  const valid = sections.length>0 && sections.every(([n,p],i) =>
    /^[a-zA-Z0-9][a-zA-Z0-9 ._-]{0,31}$/.test(n) && p>=0 && p<book.page_count && (!i||p>sections[i-1][1]));
  async function save(){
    try {
      setBusy(true);setError("");
      await api.replaceReaderIndex(book.release_id,revision,single?[]:sections,single);
      onSave(await api.readerBook(book.release_id));
      dialog.current?.close();
    } catch (e) {setError(String(e));} finally {setBusy(false);}
  }
  return <>
    <button type="button" className="btn btn-small" onClick={() => dialog.current?.showModal()}>{t("Edit index")}</button>
    <dialog ref={dialog} aria-label={t("Chapter index")} style={{maxWidth:"min(95vw,32rem)",color:"inherit",background:"var(--surface, #24313a)",borderRadius:"12px",whiteSpace:"normal"}}>
      <h3>{t("Chapter index")}</h3>
      <p>{t("Enter the chapter number and reader page on each line. Check suggested starts against the artwork.")}</p>
      <textarea style={{width:"100%"}} rows={8} disabled={single} aria-label={t("Chapters")} placeholder={"1 4\n2 28"} value={text} onChange={e=>setText(e.target.value)} />
      <button type="button" className="btn btn-small" disabled={single} onClick={()=>setText(v=>v+(v?"\n":"")+(Number(sections.at(-1)?.[0]??0)+1)+" "+(page+1))}>{t("Add current page")}</button>
      {valid && !single && sections.map(([n,p])=><button type="button" className="btn btn-small" key={p} onClick={()=>{dialog.current?.close();onPreview(p);}}>{n} · {p+1}</button>)}
      <p><label><input type="checkbox" checked={single} onChange={e=>setSingle(e.target.checked)} /> {t("No chapters")}</label></p>
      {error && <p role="alert">{error}</p>}
      <button type="button" className="btn btn-small" disabled={busy} onClick={()=>{setText(initial.map(([n,p])=>n+" "+(p+1)).join("\n"));setSingle(false);dialog.current?.close();}}>{t("Cancel")}</button>
      <button type="button" className="btn" disabled={busy||(!single&&!valid)} onClick={()=>void save()}>{t("Save")}</button>
    </dialog>
  </>;
}
