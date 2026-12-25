import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Cover, EmptyState, Icon, Spinner, StatusPill, languageName, seriesCoverUrl } from "../components";
import { Description } from "../components/Description";
import { LoadError } from "../components/LoadError";
import { publicationStatus } from "../seriesStatus";
import type { Manga, ReaderLink } from "../types";
import { t } from "../i18n";

/** A series for somebody who reads it and manages nothing. */
export default function RequesterSeriesPage({ id }: { id: string }) {
  const [series, setSeries] = useState<Manga | null>(null);
  const [reading, setReading] = useState<ReaderLink | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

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
            {reading.bookmark ? (
              <div>
                <a className="btn btn-primary" href={reading.bookmark.url}>
                  <Icon name="bookmark" /> {t("Continue from bookmark")}
                </a>{" "}
                <small className="muted">
                  {t("{label} · page {page}", { label: reading.bookmark.label, page: reading.bookmark.page_index + 1 })}
                </small>
              </div>
            ) : null}
          </div>
        </div>
      </div>
      {books.length ? (
        <section className="panel">
          <h2>{t("Read")}</h2>
          <div className="requester-books">
            {books.map((book) => <a key={book.chapter_id} className="btn" href={book.url}>{book.label}</a>)}
          </div>
        </section>
      ) : (
        <EmptyState icon="library" title={t("Nothing to read here yet")} />
      )}
    </div>
  );
}
