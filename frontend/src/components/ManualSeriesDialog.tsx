import { FormEvent, useState } from "react";
import { request } from "../api";
import { Icon, Modal, Spinner, useAppActions } from "../components";
import { t } from "../i18n";
import type { Manga } from "../types";

const wholeNumber = (value: string) => (/^\d+$/.test(value.trim()) ? Number(value) : null);

/** Adds a comic, which the catalogue of Add New does not have. */
export function ManualSeriesDialog({ initialTitle, language, onClose, onAdded }: {
  initialTitle: string;
  language: string;
  onClose: () => void;
  onAdded: (id: string) => Promise<void>;
}) {
  const { notify } = useAppActions();
  const [title, setTitle] = useState(initialTitle);
  const [authors, setAuthors] = useState("");
  const [year, setYear] = useState("");
  const [unit, setUnit] = useState<"issues" | "volumes">("issues");
  const [count, setCount] = useState("");
  const [ended, setEnded] = useState(false);
  const [saving, setSaving] = useState(false);

  const expected = wholeNumber(count);
  const published = year.trim() === "" ? undefined : wholeNumber(year);
  const ready = title.trim() !== "" && expected !== null && expected > 0 && published !== null && published !== 0;

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!ready || saving) return;
    setSaving(true);
    try {
      const work = {
        title: title.trim(),
        authors: authors.split(",").map((name) => name.trim()).filter(Boolean),
        year: published,
        work_type: "Comic",
        original_language: "en",
        language,
        expected_unit: unit,
        expected_book_count: expected,
        status: ended ? "ended" : "continuing",
      };
      const added = await request<Manga>("/api/manga/manual", { method: "POST", body: JSON.stringify(work) });
      notify("success", t("{title} added.", { title: added.title }));
      await onAdded(added.id);
    } catch (caught) {
      notify("error", caught instanceof Error ? caught.message : String(caught));
      setSaving(false);
    }
  };

  return (
    <Modal
      title={t("Add a comic by hand")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>{t("Cancel")}</button>
          <button type="submit" form="manual-series" className="btn btn-primary" disabled={!ready || saving} aria-busy={saving}>
            {saving ? <Spinner /> : <Icon name="add" />} {saving ? t("Adding…") : t("Add to library")}
          </button>
        </>
      }
    >
      <form id="manual-series" onSubmit={(event) => void save(event)}>
        <div className="form-row">
          <label htmlFor="manual-title">{t("Title")}</label>
          <input id="manual-title" className="input" maxLength={200} value={title} onChange={(event) => setTitle(event.target.value)} />
        </div>
        <div className="form-row">
          <label htmlFor="manual-authors">{t("Authors")}</label>
          <input id="manual-authors" className="input" value={authors} aria-describedby="manual-authors-hint" onChange={(event) => setAuthors(event.target.value)} />
          <p id="manual-authors-hint" className="muted small">{t("Optional. Separate names with commas.")}</p>
        </div>
        <div className="form-row">
          <label htmlFor="manual-year">{t("First year")}</label>
          <input id="manual-year" className="input" inputMode="numeric" value={year} aria-describedby="manual-year-hint" onChange={(event) => setYear(event.target.value)} />
          <p id="manual-year-hint" className="muted small">{t("Optional. If two runs share a title, write the year in the title as well: Example (2024).")}</p>
        </div>
        <div className="form-row">
          <label htmlFor="manual-unit">{t("Follow in")}</label>
          <select id="manual-unit" className="input" value={unit} onChange={(event) => setUnit(event.target.value as "issues" | "volumes")}>
            <option value="issues">{t("Single issues")}</option>
            <option value="volumes">{t("Whole volumes (books)")}</option>
          </select>
        </div>
        <div className="form-row">
          <label htmlFor="manual-count">{unit === "issues" ? t("Number of issues") : t("Number of volumes")}</label>
          <input id="manual-count" className="input" inputMode="numeric" value={count} aria-describedby="manual-count-hint" onChange={(event) => setCount(event.target.value)} />
          <p id="manual-count-hint" className="muted small">{t("Every number up to this one becomes Wanted. Raise it on the series page when more come out.")}</p>
        </div>
        <div className="form-row add-options">
          <label className="checkbox-row">
            <input type="checkbox" checked={ended} onChange={(event) => setEnded(event.target.checked)} />
            {t("The series has ended")}
          </label>
        </div>
        <p className="muted small">
          {t("Issue titles, dates and covers need a Metron account. Once it is set up, pin the comic under Metadata sources on the series page.")}
        </p>
      </form>
    </Modal>
  );
}
