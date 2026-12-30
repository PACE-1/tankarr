import { useMemo, useState, type ReactNode } from "react";
import { LibraryDate } from "./LibraryDate";
import { Cover, detectedLanguageName, formatDay, Icon, StatusPill } from "../components";
import type { ReaderLink, SeriesBookGroup, SeriesUnitChapter, SeriesUnits, VolumeMonitorState } from "../types";
import { msg, t, tn } from "../i18n";
import { countNoun } from "../seriesStatus";
import { tu, type SlotUnit } from "../slotUnit";

type UnitFilter = "all" | "problems" | "missing" | "downloaded" | "monitored";
type UnitOrder = "ascending" | "descending";
type PlanState = "book" | "assemble" | "partial" | "missing";

export type GroupActions = {
  busy: boolean;
  monitoringLocked?: boolean;
  readerLabel: string;
  bookmark?: ReaderLink["bookmark"];
  readerUrl: (releaseId: string) => string | undefined;
  onSetBookMonitoring: (book: SeriesBookGroup, state: VolumeMonitorState) => void;
  onAutomaticSearchBook: (book: SeriesBookGroup) => void;
  onSearchBook: (book: SeriesBookGroup) => void;
  onSearchTarget?: (target: { key: string; volume: string | null; chapter: string | null }) => void;
  onDeleteBookFiles: (book: SeriesBookGroup) => void;
  onRetireDuplicates: (book: SeriesBookGroup) => void;
  onChooseBookCover?: (book: SeriesBookGroup) => void;
  bookCoverUrl?: (book: SeriesBookGroup) => string | null;
  renderChapterRows: (chapters: SeriesUnitChapter[], book: SeriesBookGroup | null) => ReactNode;
};

function planOf(book: SeriesBookGroup): PlanState {
  if (book.plan_state) return book.plan_state;
  if (book.owned) return "book";
  if (book.chapter_count > 0 && book.downloaded_chapter_count >= book.chapter_count) return "assemble";
  if (book.downloaded_chapter_count > 0) return "partial";
  return "missing";
}
function isProblem(book: SeriesBookGroup): boolean {
  const plan = planOf(book);
  return !book.ignored && !book.announced && plan !== "book" && plan !== "assemble";
}
function matchesChapter(chapter: SeriesUnitChapter, filter: UnitFilter): boolean {
  if (filter === "missing") return chapter.missing || Boolean(chapter.catalogue_only && !chapter.downloaded && !chapter.covered_by_volume && !chapter.ignored);
  if (filter === "downloaded") return chapter.downloaded;
  if (filter === "monitored") return chapter.monitored && !chapter.ignored;
  return true;
}
function matchesBook(book: SeriesBookGroup, filter: UnitFilter): boolean {
  if (filter === "problems") return isProblem(book);
  if (filter === "missing") return !book.ignored && ((book.expected && ["missing", "unmapped"].includes(book.status)) || Boolean(book.catalogue_only && !book.owned));
  if (filter === "downloaded") return book.owned;
  if (filter === "monitored") return book.monitored && !book.ignored;
  return true;
}
function orderedRows<T>(items: T[], order: UnitOrder): T[] {
  return order === "descending" ? [...items].reverse() : items;
}
const PLAN_LABEL: Record<PlanState, string> = { book: msg("Book"), assemble: msg("From chapters"), partial: msg("In part"), missing: msg("Missing") };
const PLAN_KIND: Record<PlanState, string> = { book: "success", assemble: "info", partial: "warn", missing: "danger" };

function ChapterTable({ chapters, unit = "chapter", book, order, renderRows }: { chapters: SeriesUnitChapter[]; unit?: SlotUnit; book: SeriesBookGroup | null; order: UnitOrder; renderRows: GroupActions["renderChapterRows"] }) {
  const ordered = orderedRows(chapters, order);
  return <div className="data-table-frame">
    <table className="table chapter-table">
      <thead><tr><th className="col-monitor" aria-label={t("Monitored")} /><th className="col-chapter">{tu(unit, "Chapter")}</th><th className="col-status">{t("Status")}</th><th className="col-actions" aria-label={t("Actions")} /></tr></thead>
      <tbody>{renderRows(ordered, book)}</tbody>
    </table>
  </div>;
}

function BookRow({ book, chapters, filter, order, ...actions }: GroupActions & {
  book: SeriesBookGroup; chapters: SeriesUnitChapter[]; filter: UnitFilter; order: UnitOrder;
}) {
  const plan = planOf(book);
  const [collapsedOverride, setCollapsedOverride] = useState<boolean | null>(null);
  const collapsed = collapsedOverride ?? (book.owned || (filter === "all" && plan === "book"));
  // Owned volumes have the same presentation regardless of source chapter indexing.
  // Separate releases remain an explicit secondary view, never an implied contents list.
  const inferred = Boolean(book.estimated && !book.map_sources?.some((source) => ["operator", "ocr", "content", "source_tags"].includes(source)));
  const visibleChapters = book.owned
    ? chapters.filter((chapter) => inferred
      ? chapter.files.length > 0 || chapter.downloaded
      : chapter.releases.length > 0 || chapter.files.length > 0 || chapter.downloaded)
    : chapters;
  const canExpand = book.owned ? visibleChapters.length > 0 : book.chapter_count > 0 || chapters.length > 0;
  const url = book.open_release_id ? actions.readerUrl(book.open_release_id) : undefined;
  const bookmark = actions.bookmark;
  const containsBookmark = bookmark && (
    book.open_release_id === bookmark.chapter_id
    || book.files.some((file) => file.id === bookmark.chapter_id)
    || book.chapters.some((chapter) => chapter.releases.some((release) => release.id === bookmark.chapter_id))
  );
  const coverUrl = actions.bookCoverUrl?.(book) ?? null;
  const file = book.files.find((item) => item.id === book.open_release_id) ?? book.files[0];
  const degraded = file?.page_quality?.verdict === "degraded" ? file.page_quality : null;
  const bookDetails = book.pages ? tn(book.pages, "{count} page", "{count} pages") : t("On disk");
  const description = book.owned
    ? bookDetails
    : book.announced && book.release_date ? t("On sale {date}", { date: formatDay(book.release_date) })
    : book.plan_text
      ?? (plan === "book" ? bookDetails
      : plan === "assemble" ? t("All chapters on disk")
        : plan === "partial" ? t("{downloaded} of {total} chapters", { downloaded: book.downloaded_chapter_count, total: book.chapter_count })
          : t("Search the book, then chapters"));
  const primary = !book.announced && (plan === "missing" || plan === "partial")
      ? <button type="button" className="btn btn-small" disabled={actions.busy} aria-label={t("Automatically search book {volume}", { volume: book.volume })} onClick={() => actions.onAutomaticSearchBook(book)}>{t("Search")}</button>
      : null;
  return <section className={`book-row${book.estimated && !book.owned ? " is-estimated" : ""}${book.ignored ? " is-ignored" : ""}`} aria-label={t("Book {volume}", { volume: book.volume })}>
    <div className="book-row-line">
      {canExpand && !book.owned
        ? <button type="button" className="volume-toggle" aria-expanded={!collapsed} aria-label={collapsed ? t("Expand book {volume}", { volume: book.volume }) : t("Collapse book {volume}", { volume: book.volume })} onClick={() => setCollapsedOverride(!collapsed)}><Icon name={collapsed ? "chevronRight" : "chevronDown"} /></button>
        : <span className="volume-toggle volume-toggle-empty" />}
      <h3 className="book-row-title">
        {coverUrl ? <Cover url={coverUrl} title={t("Book {volume}", { volume: book.volume })} className="volume-cover" /> : null}
        {t("Book")} {book.volume}{book.chapter_span && <span className="small"> · {t("Chapters")} {book.chapter_span}</span>}{book.no_chapters && <span className="small"> · {t("No chapters")}</span>}
      </h3>
      <div className="book-row-mid">
        {degraded ? <StatusPill kind="warn"><span title={degraded.reason}>{t("Degraded pages")}</span></StatusPill>
          : <StatusPill kind={book.ignored ? "muted" : book.announced || (book.catalogue_only && !book.owned) ? "info" : PLAN_KIND[plan]}>{book.ignored ? t("Ignored") : book.announced ? t("Announced") : book.catalogue_only && !book.owned ? t("In catalogue") : t(PLAN_LABEL[plan])}</StatusPill>}
        {book.language_check && book.language_check.verdict !== "confirmed" ? <StatusPill kind="warn">
          <span title={t("Pages read: {count}. This is only a report: the book stays in the library and can be read.", { count: book.language_check.pages_read })}>
            {book.language_check.detected ? t("Looks like {language}", { language: detectedLanguageName(book.language_check.detected) }) : t("Language unclear")}
          </span>
        </StatusPill> : null}
        {containsBookmark ? <a className="bookmark-location" href={bookmark.url} target="_blank" rel="noreferrer">
          <Icon name="bookmark" size={14} /> {t("{label} · page {page} · Continue", { label: bookmark.label, page: bookmark.page_index + 1 })}
        </a> : null}
        <div className="book-row-details">
          <span className="book-row-text muted small" title={description}>{description}</span>
          {file ? <LibraryDate value={file.library_added_at} estimated={file.library_added_estimated} /> : null}
        </div>
      </div>
      <div className="book-row-actions">
        {primary}
        {!book.owned ? <button type="button" className="btn btn-ghost btn-small btn-icon" disabled={actions.busy} aria-label={t("Interactive search for book {volume}", { volume: book.volume })} title={t("Interactive search")} onClick={() => actions.onSearchBook(book)}><Icon name="user" size={14} /></button> : null}
        {url ? <a className="btn btn-ghost btn-small btn-icon" href={url} target="_blank" rel="noreferrer" aria-label={t("Read book {volume} in {reader}", { volume: book.volume, reader: actions.readerLabel })} title={url.startsWith("#/") ? t("Read") : t("Read in {reader}", { reader: actions.readerLabel })}><Icon name="library" size={14} /></a> : null}
        <details className="row-menu">
          <summary className="btn btn-ghost btn-small btn-icon" aria-label={t("More actions for book {volume}", { volume: book.volume })} title={t("More")}>⋯</summary>
          <div className="row-menu-panel">
            <label className="row-menu-item">{t("Monitoring")}
              <select className="input volume-monitor-select" aria-label={t("Monitoring for book {volume}", { volume: book.volume })} value={book.volume_monitor_state} disabled={actions.busy || actions.monitoringLocked} title={actions.monitoringLocked ? t("The series is manually marked up to date") : undefined} onChange={(event) => actions.onSetBookMonitoring(book, event.target.value as VolumeMonitorState)}>
                <option value="automatic">{t("Automatic")}</option><option value="monitored">{t("Monitored")}</option><option value="ignored">{t("Ignored")}</option>
              </select>
            </label>
            {actions.onChooseBookCover ? <button type="button" className="row-menu-item" disabled={actions.busy} aria-label={t("Choose cover for book {volume}", { volume: book.volume })} onClick={() => actions.onChooseBookCover?.(book)}><Icon name="image" size={14} /> {t("Choose cover…")}</button> : null}
            {book.owned && canExpand ? <button type="button" className="row-menu-item" aria-expanded={!collapsed} aria-label={collapsed ? t("Show separate chapter releases for book {volume}", { volume: book.volume }) : t("Hide separate chapter releases for book {volume}", { volume: book.volume })} onClick={() => setCollapsedOverride(!collapsed)}>{collapsed ? t("Show separate chapter releases") : t("Hide separate chapter releases")}</button> : null}
            {plan === "assemble" ? <button type="button" className="row-menu-item" disabled={actions.busy} aria-label={t("Automatically search book {volume}", { volume: book.volume })} onClick={() => actions.onAutomaticSearchBook(book)}><Icon name="search" size={14} /> {t("Search the book file")}</button> : null}
            {book.owned ? <button type="button" className="row-menu-item" disabled={actions.busy} aria-label={t("Interactive search for book {volume}", { volume: book.volume })} onClick={() => actions.onSearchBook(book)}><Icon name="user" size={14} /> {t("Interactive search")}</button> : null}
            {book.duplicate_file_count > 0 && book.duplicate_release_ids.length > 0 ? <button type="button" className="row-menu-item" disabled={actions.busy} aria-label={t("Retire duplicate chapters in book {volume}", { volume: book.volume })} onClick={() => actions.onRetireDuplicates(book)}>{tn(book.duplicate_file_count, "Retire {count} duplicate chapter file…", "Retire {count} duplicate chapter files…")}</button> : null}
            {book.files.length > 0 ? <button type="button" className="row-menu-item" disabled={actions.busy} aria-label={t("Delete files for book {volume}", { volume: book.volume })} onClick={() => actions.onDeleteBookFiles(book)}><Icon name="trash" size={14} /> {t("Delete files…")}</button> : null}
          </div>
        </details>
      </div>
    </div>
    {book.redundant_book ? <p className="book-row-note muted small">{t("This book is redundant: the whole series completes from chapters.")}</p> : null}
    {canExpand && !collapsed
      ? <div className="book-row-detail">
        {book.suspect && book.chapters.length > 0 ? <p className="muted small">{book.retirement_note || t("Separate chapter files are preserved until their contents can be matched to this book.")}</p> : null}
        {plan === "book" ? <p className="muted small book-row-plan">{t("Book on disk. Separate chapter releases:")}</p> : null}
        {visibleChapters.length > 0 ? <ChapterTable key={filter} chapters={visibleChapters} book={book} order={order} renderRows={actions.renderChapterRows} /> : <p className="muted small">{t("No chapters match this filter.")}</p>}
      </div>
      : null}
  </section>;
}

function describeConfidence(data: SeriesUnits): string {
  const confidence = data.map_confidence;
  if (!confidence) return data.mode === "grouped" ? t("Book boundaries: exact map.") : t("Book boundaries: not known.");
  const sources = confidence.sources.length ? confidence.sources.join(", ") : t("none");
  if (confidence.level === "exact") return confidence.sources.includes("operator")
    ? t("Book boundaries: manually saved; editorial accuracy has not been independently verified.")
    : t("Book boundaries: mapped ({sources}).", { sources });
  if (confidence.level === "estimated") return t("Chapter placement inside the books is not verified.");
  if (confidence.level === "partial" && confidence.unknown_books) return tn(confidence.unknown_books, "Book boundaries: {sources}; {count} book has no verified chapter assignment.", "Book boundaries: {sources}; {count} books have no verified chapter assignment.", { sources });
  if (confidence.level === "partial") return tn(confidence.estimated_books, "Book boundaries: {sources}; {count} book has no verified chapter assignment.", "Book boundaries: {sources}; {count} books have no verified chapter assignment.", { sources });
  return t("Book boundaries: not known.");
}

function CompletenessSummary({ data }: { data: SeriesUnits }) {
  const counts = data.completeness;
  if (!counts) return null;
  const chapters = [...data.books.flatMap((book) => book.chapters), ...data.unassigned_chapters];
  const mappedBookCoverage = counts.owned_books > 0 && counts.indexed_chapters > 0 && chapters.length > 0
    && chapters.every((chapter) => chapter.downloaded || Boolean(chapter.covered_by_volume));
  const unmappedBookCoverage = counts.owned_books > 0 && counts.indexed_chapters_on_disk < counts.indexed_chapters && !mappedBookCoverage;
  return <p className="muted small" aria-label={t("Library completeness")}>
    {mappedBookCoverage ? <><b>{counts.indexed_chapters}</b> {t("chapters indexed; covered by the owned books.")} </>
      : unmappedBookCoverage ? <>{t("{count} chapters indexed; their coverage inside the owned books is not fully mapped.", { count: counts.indexed_chapters })} </>
        : counts.indexed_chapters > 0 ? <>{t("Indexed chapter content: {onDisk}/{indexed} on disk.", { onDisk: counts.indexed_chapters_on_disk, indexed: counts.indexed_chapters })} </> : <>{t("Chapter coverage is not enumerated.")} </>}
    {t("Edition files: {owned}/{expected} books.", { owned: counts.owned_books, expected: counts.expected_books ?? "?" })}
  </p>;
}

function QuickTargetSearch({
  defaultKind, unit = "chapter",
  busy,
  onSearchTarget,
}: {
  defaultKind: "volume" | "chapter";
  unit?: SlotUnit;
  busy: boolean;
  onSearchTarget: (target: { key: string; volume: string | null; chapter: string | null }) => void;
}) {
  const [kind, setKind] = useState<"volume" | "chapter">(defaultKind);
  const [number, setNumber] = useState("");
  const trimmed = number.trim();
  const submit = () => {
    if (!trimmed) return;
    if (kind === "volume") {
      onSearchTarget({ key: `volume:${trimmed}`, volume: trimmed, chapter: null });
    } else {
      onSearchTarget({ key: `chapter:${trimmed}`, volume: null, chapter: trimmed });
    }
  };
  return <form className="toolbar-group" onSubmit={(event) => { event.preventDefault(); submit(); }}>
    <select className="input" aria-label={t("Quick search unit type")} value={kind} onChange={(event) => setKind(event.target.value as "volume" | "chapter")}>
      {unit !== "book" ? <option value="volume">{t("Volume")}</option> : null}
      <option value="chapter">{tu(unit, "Chapter")}</option>
    </select>
    <input
      className="input"
      type="text"
      inputMode="decimal"
      size={5}
      placeholder={kind === "volume" ? t("Vol #") : tu(unit, "Ch #")}
      aria-label={t("Quick search unit number")}
      value={number}
      onChange={(event) => setNumber(event.target.value)}
    />
    <button type="submit" className="btn btn-small" disabled={busy || !trimmed} title={tu(unit, "Interactive search for this volume or chapter")}>
      <Icon name="search" size={13} /> {t("Find")}
    </button>
  </form>;
}

export default function SeriesUnitGroups({ data, onSetBoundaries, ongoing = false, unit = "chapter", ...actions }: GroupActions & {
  data: SeriesUnits;
  onSetBoundaries: () => void;
  ongoing?: boolean;
  unit?: SlotUnit;
}) {
  const form: "volumes" | "chapters" = data.form ?? (data.books.length ? "volumes" : "chapters");
  const preference = data.preference ?? "volumes";
  const uniform = data.uniform ?? "mixed";
  const hasProblem = data.books.some(isProblem);
  const [filter, setFilter] = useState<UnitFilter>("all");
  const [order, setOrder] = useState<UnitOrder>("ascending");
  const books = useMemo(() => {
    const matching = data.books.map((book) => ({ book, chapters: book.chapters.filter((chapter) => matchesChapter(chapter, filter === "problems" ? "all" : filter)) }))
      .filter(({ book, chapters }) => matchesBook(book, filter) || (filter !== "problems" && chapters.length > 0));
    return orderedRows(matching, order);
  }, [data.books, filter, order]);
  const allChapters = useMemo(() => {
    const merged = [...data.books.flatMap((book) => book.chapters), ...data.unassigned_chapters];
    return merged.filter((chapter) => matchesChapter(chapter, filter === "problems" ? "missing" : filter));
  }, [data.books, data.unassigned_chapters, filter]);
  const unassigned = useMemo(() => data.unassigned_chapters.filter((chapter) => matchesChapter(chapter, filter === "problems" ? "missing" : filter)), [data.unassigned_chapters, filter]);

  const owned = data.books.filter((book) => book.owned).length;
  const assemble = data.books.filter((book) => planOf(book) === "assemble" && !book.owned).length;
  const problems = data.books.filter(isProblem).length;
  const completeBooks = uniform === "books" && data.expected_book_count !== null && data.expected_book_count > 0
    && data.books.filter((book) => book.expected && book.owned).length >= data.expected_book_count
    && data.books.every((book) => book.owned);

  if (form === "chapters") {
    const all = [...data.books.flatMap((book) => book.chapters), ...data.unassigned_chapters];
    const onDisk = all.filter((chapter) => chapter.downloaded).length;
    const coveredByBooks = all.filter((chapter) => !chapter.downloaded && Boolean(chapter.covered_by_volume)).length;
    const ownedBooks = orderedRows(data.books.filter((book) => book.owned), order);
    const chapterFilesComplete = ownedBooks.length > 0 && all.length > 0 && onDisk === all.length;
    const hideBooks = (ongoing && all.length > 0) || chapterFilesComplete;
    return <section aria-label={tu(unit, "Series chapters")}>
      <div className="toolbar">
        <h2>{tu(unit, "Chapters")}</h2>
        <div className="toolbar-group">
          <label>{t("Show")} <select className="input" aria-label={t("Filter series units")} value={filter} onChange={(event) => setFilter(event.target.value as UnitFilter)}>
            <option value="all">{t("All")}</option><option value="missing">{t("Missing")}</option><option value="downloaded">{t("Downloaded")}</option><option value="monitored">{t("Monitored")}</option>
          </select></label>
          <label>{t("Number")} <select className="input" aria-label={t("Order series units")} value={order} onChange={(event) => setOrder(event.target.value as UnitOrder)}>
            <option value="ascending">{t("Ascending")}</option><option value="descending">{t("Descending")}</option>
          </select></label>
          {actions.onSearchTarget ? <QuickTargetSearch defaultKind="chapter" unit={unit} busy={actions.busy} onSearchTarget={actions.onSearchTarget} /> : null}
        </div>
      </div>
      <p className="muted small units-summary">
        {tu(unit, "{onDisk} of {total} chapters on disk{reason}.", { onDisk, total: all.length, reason: data.form_reason ? ` · ${data.form_reason}` : "" })}
        {coveredByBooks > 0 ? <>{" · "}{t("{count} in owned books", { count: coveredByBooks })}</> : null}
        {data.english_volume_count || data.official_latest_chapter ? <>{" · "}{t("Official (EN):")}{data.english_volume_count ? ` ${t("Vol. {volume}", { volume: data.english_volume_count })}` : ""}{data.english_volume_count && data.official_latest_chapter ? " ·" : ""}{data.official_latest_chapter ? ` ${t("Ch. {chapter}", { chapter: data.official_latest_chapter })}` : ""}</> : null}
        {data.catalogue_volume_count || data.catalogue_chapter_count ? <>{" · "}{t("Catalogue:")}{data.catalogue_volume_count ? ` ${tn(data.catalogue_volume_count, "{count} book", "{count} books")}` : ""}{data.catalogue_volume_count && data.catalogue_chapter_count ? " ·" : ""}{data.catalogue_chapter_count ? ` ${data.catalogue_chapter_count} ${countNoun(unit, data.catalogue_chapter_count)}` : ""}</> : null}
      </p>
      {!hideBooks && (unit === "chapter" || data.books.length > 0) ? <CompletenessSummary data={data} /> : null}
      {!hideBooks && ownedBooks.length > 0 ? <section className="volume-section" aria-label={t("Readable books")}>
        <header className="volume-header"><h2>{t("Books on disk")}</h2><span className="muted small">{t("Open a book to read chapters stored inside it.")}</span></header>
        {ownedBooks.map((book) => <BookRow key={book.key} book={book} chapters={[]} filter={filter} order={order} {...actions} />)}
      </section> : null}
      {!hideBooks && data.books.length > 0 ? <p className="muted small units-map"><button type="button" className="link-button" onClick={onSetBoundaries}>{t("Edit book boundaries")}</button></p> : null}
      {data.warning ? <p className="muted">{data.warning}</p> : null}
      <section className="volume-section" aria-label={tu(unit, "Chapters")}>
        {allChapters.length ? <ChapterTable key={filter} chapters={allChapters} unit={unit} book={null} order={order} renderRows={actions.renderChapterRows} /> : <p className="muted small">{filter === "all" ? tu(unit, "No chapters are indexed.") : tu(unit, "No chapters match this filter.")}</p>}
      </section>
    </section>;
  }

  return <section aria-label={t("Series books and chapters")}>
    <div className="toolbar">
      <h2>{t("Books")}</h2>
      <div className="toolbar-group">
        <label>{t("Show")} <select className="input" aria-label={t("Filter series units")} value={filter} onChange={(event) => setFilter(event.target.value as UnitFilter)}>
          <option value="all">{t("All")}</option><option value="problems">{t("Problems only")}</option><option value="missing">{t("Missing")}</option><option value="downloaded">{t("Downloaded")}</option><option value="monitored">{t("Monitored")}</option>
        </select></label>
        <label>{t("Number")} <select className="input" aria-label={t("Order series units")} value={order} onChange={(event) => setOrder(event.target.value as UnitOrder)}>
          <option value="ascending">{t("Ascending")}</option><option value="descending">{t("Descending")}</option>
        </select></label>
        {actions.onSearchTarget ? <QuickTargetSearch defaultKind="volume" busy={actions.busy} onSearchTarget={actions.onSearchTarget} /> : null}
      </div>
    </div>
    <p className="muted small units-summary">
      {completeBooks ? <>{tn(owned, "{count} book on disk · All expected book files present", "{count} books on disk · All expected book files present")}</> : <>
      {tn(owned, "{count} book on disk", "{count} books on disk")} · {t("{count} groups covered by chapters", { count: assemble })} · {t("{count} incomplete", { count: problems })}
      {" · "}{t("form:")} <b>{uniform === "books" ? t("all books") : uniform === "chapters" ? t("all chapters") : t("mixed")}</b>
      {" · "}{t("preference:")} <b>{preference === "chapters" ? t("chapters first") : t("books first")}</b>
      {data.edition_book_count !== null ? <> · {t("Managed edition: {count} books.", { count: data.edition_book_count })}</> : null}
      {data.form_reason ? <> · {data.form_reason}</> : null}
      </>}
      {data.english_volume_count || data.official_latest_chapter ? <>{" · "}{t("Official (EN):")}{data.english_volume_count ? ` ${t("Vol. {volume}", { volume: data.english_volume_count })}` : ""}{data.english_volume_count && data.official_latest_chapter ? " ·" : ""}{data.official_latest_chapter ? ` ${t("Ch. {chapter}", { chapter: data.official_latest_chapter })}` : ""}</> : null}
    </p>
    <CompletenessSummary data={data} />
    {data.content_notes?.length ? <p className="muted small units-map">{data.content_notes.join(" ")}</p> : null}
    {unit === "chapter" ? <p className="muted small units-map">{describeConfidence(data)} <button type="button" className="link-button" onClick={onSetBoundaries}>{completeBooks ? t("Edit book boundaries") : data.mode === "flat" ? t("Set boundaries") : t("Correct the map")}</button>{hasProblem && filter === "all" ? <> · <button type="button" className="link-button" onClick={() => setFilter("problems")}>{t("Problems only")}</button></> : null}</p> : null}
    {data.warning ? <p className="muted">{data.warning}</p> : null}
    {books.map(({ book, chapters }) => <BookRow key={book.key} book={book} chapters={chapters} filter={filter} order={order} {...actions} />)}
    {!books.length ? <p className="muted">{filter === "all" ? t("No book releases are available.") : filter === "problems" ? t("No problems: every book is on disk or completes from its chapters.") : t("No books match this filter.")}</p> : null}
    {data.unassigned_chapters.length > 0 ? <section className="volume-section" aria-label={t("Chapters without a book assignment")}>
      <header className="volume-header"><h2>{t("Chapters without a book assignment")}</h2><span className="muted small">{t("{onDisk}/{total} on disk · The available chapter map does not establish which book contains these chapters.", { onDisk: data.unassigned_chapters.filter((chapter) => chapter.downloaded).length, total: data.unassigned_chapters.length })}</span></header>
      {unassigned.length ? <ChapterTable key={filter} chapters={unassigned} book={null} order={order} renderRows={actions.renderChapterRows} /> : <p className="muted small">{t("No chapters match this filter.")}</p>}
    </section> : null}
  </section>;
}
