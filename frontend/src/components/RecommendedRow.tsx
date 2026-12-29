import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { api } from "../api";
import { Icon, Spinner, useApp } from "../components";
import type { DiscoverList, DiscoverTitle } from "../types";
import { t } from "../i18n";
import { TitleStrip } from "./DiscoverTitles";

/** Titles like the ones the user reads. Without any there is no section. */
export function RecommendedRow({ select, onAdd, onLoaded }: {
  select: (works: DiscoverTitle[]) => DiscoverTitle[];
  onAdd: (work: DiscoverTitle) => void;
  onLoaded: (row: string) => void;
}) {
  const { notify } = useApp();
  const heading = useId();
  const undo = useRef<HTMLButtonElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const [list, setList] = useState<DiscoverList | null>(null);
  const [failed, setFailed] = useState(false);
  const [hidden, setHidden] = useState<DiscoverTitle | null>(null);
  const [left, setLeft] = useState<string[]>([]);

  useEffect(() => {
    let current = true;
    // The other lists stand on their own when this one fails.
    api.recommendations()
      .then((value) => { if (current) setList(value); })
      .catch(() => { if (current) setFailed(true); });
    return () => { current = false; };
  }, []);
  useEffect(() => { if (list || failed) onLoaded("recommended"); }, [list, failed, onLoaded]);
  // The button that was pressed is gone, so the keyboard goes on at Undo.
  useLayoutEffect(() => { if (hidden) undo.current?.focus(); }, [hidden]);

  const change = async (work: DiscoverTitle, dismissed: boolean) => {
    try {
      await api.dismissTitle(work.id, dismissed);
      setLeft((ids) => dismissed ? [...ids, work.id] : ids.filter((id) => id !== work.id));
      setHidden(dismissed ? work : null);
      if (!dismissed) title.current?.focus();
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
    }
  };

  if (failed || (list && !list.results.length)) return null;
  const works = select(list?.results ?? []).filter((work) => !left.includes(work.id));
  return (
    <section className="discover-row" aria-labelledby={heading} data-row="recommended">
      <div className="discover-row-heading"><h2 id={heading} ref={title} tabIndex={-1}>{t("Because you read")}</h2></div>
      {list ? null : <Spinner />}
      {hidden ? (
        <p className="muted small" role="status">
          {t("{title} is not suggested any more.", { title: hidden.title })}{" "}
          <button ref={undo} type="button" className="btn btn-small" onClick={() => void change(hidden, false)}>{t("Undo")}</button>
        </p>
      ) : null}
      {list && !works.length ? (
        <p className="muted">
          {/* Only a filter that removed titles is blamed for an empty row. */}
          {select(list.results).length ? t("No more suggestions for now.") : t("No titles match the filters.")}
        </p>
      ) : null}
      {works.length ? (
        <TitleStrip
          works={works}
          onAdd={onAdd}
          label={t("Because you read")}
          extra={(work) => (
            <>
              <p className="muted small discover-reason">
                {t("Because you read {titles}", { titles: (work.because ?? []).map((cause) => cause.title).join(", ") })}
              </p>
              <button type="button" className="btn btn-small" aria-label={t("Do not suggest {title}", { title: work.title })} onClick={() => void change(work, true)}>
                <Icon name="close" size={14} /> {t("Not for me")}
              </button>
            </>
          )}
        />
      ) : null}
    </section>
  );
}
