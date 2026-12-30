import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Cover, EmptyState, Icon, Spinner, StatusPill, languageName, seriesCoverUrl } from "../components";
import { Description } from "../components/Description";
import { RequestDialog, useRequestOptions } from "../components/RequestDialog";
import { LoadError } from "../components/LoadError";
import { publicationStatus } from "../seriesStatus";
import type { DiscoverTitle, Manga, ReaderBookLink, ReaderLink } from "../types";
import { t, tn } from "../i18n";

/** A long run without volumes is shown in parts of this size. */
const PART = 25;

type BookGroup = { title: string; books: ReaderBookLink[] };

/** Neighbouring books of one volume. The reading order never changes. */
function groupBooks(books: ReaderBookLink[]): BookGroup[] {
  const runs: { key: string; books: ReaderBookLink[] }[] = [];
  for (const book of books) {
    const key = book.unit === "volume" ? "volumes" : book.volume ? `volume ${book.volume}` : "chapters";
    if (runs.at(-1)?.key === key) runs.at(-1)!.books.push(book);
    else runs.push({ key, books: [book] });
  }
  return runs.flatMap(({ key, books }) => {
    if (key === "volumes") return [{ title: t("Volumes"), books }];
    if (key !== "chapters") return [{ title: t("Volume {number}", { number: books[0].volume! }), books }];
    if (books.length <= PART) return [{ title: t("Chapters"), books }];
    const parts: BookGroup[] = [];
    for (let start = 0; start < books.length; start += PART) {
      const part = books.slice(start, start + PART);
      parts.push({
        title: part.length > 1
          ? t("{first} – {last}", { first: part[0].label ?? "", last: part.at(-1)!.label ?? "" })
          : part[0].label ?? "",
        books: part,
      });
    }
    return parts;
  });
}

/** A series for somebody who reads it and manages nothing. */
export default function RequesterSeriesPage({ id }: { id: string }) {
  const [series, setSeries] = useState<Manga | null>(null);
  const [reading, setReading] = useState<ReaderLink | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [asking, setAsking] = useState(false);
  const options = useRequestOptions();

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [manga, link] = await Promise.all([api.manga(id), api.readerLink(id)]);
      setSeries(manga);
      setReading(link);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setLoading(false);
    }
  }, [id]);

  useEffect(() => { void load(); }, [load]);

  if (error) {
    return (
      <div className="page">
        <LoadError message={error} retryLabel={t("Retry series")} retry={() => void load()} loading={loading} hasData={false} />
      </div>
    );
  }
  if (!series || !reading) return <div className="page"><Spinner /></div>;

  const publication = publicationStatus(series);
  const authors = series.metadata?.authors?.length ? series.metadata.authors : series.authors;
  const description = series.metadata?.description || series.description;
  const books = reading.books ?? [];
  // The bookmark is the only progress there is: the books before it are read.
  const current = books.findIndex((book) => book.chapter_id === reading.bookmark?.chapter_id);
  const position = new Map(books.map((book, index) => [book.chapter_id, index]));
  const groups = groupBooks(books);
  return (
    <div className="page">
      <div className="series-hero">
        <div className="series-hero-content">
          <Cover url={seriesCoverUrl(series)} title={series.title} className="series-poster" />
          <div className="series-info">
            <h1>{series.title}</h1>
            <div className="chip-row">
              <StatusPill kind={publication.kind} title={publication.title}>{publication.label}</StatusPill>
              <StatusPill kind="muted">{languageName(series.preferred_language)}</StatusPill>
            </div>
            <span className="series-authors">{authors.join(", ")}</span>
            {description ? <Description text={description} /> : null}
            <div className="requester-actions">
              {reading.bookmark ? (
                <a className="btn btn-primary" href={reading.bookmark.url}>
                  <Icon name="bookmark" /> {t("Continue reading")}
                </a>
              ) : books.length ? (
                <a className="btn btn-primary" href={books[0].url}>
                  <Icon name="library" /> {t("Start reading")}
                </a>
              ) : null}
              {options && reading.title_id ? (
                <button type="button" className="btn" onClick={() => setAsking(true)}>
                  <Icon name="add" /> {t("Request more")}
                </button>
              ) : null}
              {reading.bookmark ? (
                <small className="muted">
                  {t("{label} · page {page}", { label: reading.bookmark.label, page: reading.bookmark.page_index + 1 })}
                </small>
              ) : null}
            </div>
          </div>
        </div>
      </div>
      {books.length ? (
        <section className="panel">
          <h2>{t("Read")}</h2>
          {current > 0 ? <p className="muted small">{t("Everything before your bookmark is marked as read.")}</p> : null}
          {groups.map((group, index) => {
            const first = position.get(group.books[0].chapter_id)!;
            const read = Math.max(0, Math.min(group.books.length, current - first));
            const open = current < 0 ? index === 0 : current >= first && current < first + group.books.length;
            return (
              <details key={group.books[0].chapter_id} className="requester-group" open={open}>
                <summary>
                  <strong>{group.title}</strong>{" "}
                  <span className="muted small">
                    {read ? t("{read} of {total} read", { read, total: group.books.length }) : tn(group.books.length, "{count} book", "{count} books")}
                  </span>
                </summary>
                <div className="requester-books">
                  {group.books.map((book, offset) => {
                    const place = first + offset;
                    return (
                      <a
                        key={book.chapter_id}
                        className={`btn${place < current ? " book-read" : place === current ? " book-current" : ""}`}
                        aria-current={place === current ? "true" : undefined}
                        href={book.url}
                      >
                        {place < current ? <Icon name="check" size={14} /> : place === current ? <Icon name="bookmark" size={14} /> : null}
                        {book.label}
                        {place < current ? <span className="visually-hidden">{t("(read)")}</span> : null}
                      </a>
                    );
                  })}
                </div>
              </details>
            );
          })}
        </section>
      ) : (
        <EmptyState icon="library" title={t("Nothing to read here yet")} />
      )}
      {asking && options && reading.title_id ? (
        <RequestDialog
          work={{ id: reading.title_id, title: series.title } as DiscoverTitle}
          options={options}
          onClose={() => setAsking(false)}
          onRequested={() => setAsking(false)}
        />
      ) : null}
    </div>
  );
}
