import { type ReactNode, useId, useState } from "react";
import { Icon } from "../components";
import { t } from "../i18n";

/** Filter and sort controls beside a search field. A phone shows one button
 * with the number of filters in use; wider screens show the controls. */
export function FilterPanel({ active, children }: { active: number; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <>
      <button type="button" className="btn filters-toggle" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
        <Icon name="settings" /> {active ? t("Filters ({count})", { count: active }) : t("Filters")}
      </button>
      <div id={id} className={`filter-fields${open ? " open" : ""}`}>{children}</div>
    </>
  );
}
