import { useEffect, useState } from "react";
import { api } from "../api";
import type { RequestQuota as Quota } from "../types";
import { t, tn } from "../i18n";

/** What is left of the user's limit; nothing when there is none. */
export function RequestQuota() {
  const [quota, setQuota] = useState<Quota | null>(null);
  useEffect(() => {
    let current = true;
    // The server checks the limit again; without an answer nothing is shown.
    api.requestOptions().then((options) => { if (current) setQuota(options.quota); }).catch(() => undefined);
    return () => { current = false; };
  }, []);
  if (!quota) return null;
  const { left, limit, days } = quota;
  return (
    <p className="muted small" role="status">
      {quota.unit === "volumes"
        ? t("You can still request {left} of {limit} volumes.", { left, limit })
        : t("You can still request {left} of {limit} titles.", { left, limit })}
      {" "}
      {tn(days, "The limit counts the last {count} day.", "The limit counts the last {count} days.")}
    </p>
  );
}
