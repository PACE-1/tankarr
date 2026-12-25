import { t } from "../i18n";
import type { ReleaseDecision } from "../types";

/** Whether an automatic search would take this release, and why not. */
export function ReleaseVerdict({ decision }: { decision?: ReleaseDecision }) {
  if (!decision) return null;
  return (
    <div className="manual-release-selection muted small" aria-label={t("Automatic selection")}>
      {decision.accepted ? t("Accepted automatically:") : t("Rejected automatically:")}{" "}
      {decision.reasons.join(" · ")}
    </div>
  );
}
