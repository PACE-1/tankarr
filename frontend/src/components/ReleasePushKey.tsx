import { useEffect, useState } from "react";
import { api } from "../api";
import { useApp } from "../components";
import { t } from "../i18n";

/** The key of a tool that announces releases: created here, off until then. */
export default function ReleasePushKey() {
  const { notify } = useApp();
  const [key, setKey] = useState<string | null>(null);
  const [visible, setVisible] = useState(false);
  const [busy, setBusy] = useState(true);

  useEffect(() => {
    let cancelled = false;
    api
      .releasePushKey()
      .then((result) => {
        if (cancelled) return;
        setKey(result.api_key);
        setBusy(false);
      })
      .catch(() => {
        // Unknown whether one exists: offer no button that would replace it.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const change = async (question: string | null, action: () => Promise<string | null>) => {
    if (question && !window.confirm(question)) return;
    setBusy(true);
    try {
      const next = await action();
      setKey(next);
      setVisible(next !== null);
    } catch (caught) {
      notify("error", String(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <strong>{t("Release push key")}</strong>
      <p className="muted small">
        {t("Lets a tool that announces releases send them to Tankarr, and nothing else. It works only for")}{" "}
        <code>POST /api/release/push</code>. {t("There is none until you create it.")}
      </p>
      <div className="form-row setting-test-row">
        {key ? (
          <>
            <code className="api-key-value" aria-label={t("Release push key")}>
              {visible ? key : "•".repeat(32)}
            </code>
            <button type="button" className="btn btn-small" onClick={() => setVisible((shown) => !shown)}>
              {visible ? t("Hide") : t("Show")}
            </button>
          </>
        ) : null}
        <button
          type="button"
          className="btn btn-small"
          disabled={busy}
          onClick={() =>
            void change(
              key
                ? t("Replace the release push key? The tool using the current one stops working until it gets the new one.")
                : null,
              async () => (await api.createReleasePushKey()).api_key,
            )
          }
        >
          {key ? t("Regenerate") : t("Create key")}
        </button>
        {key ? (
          <button
            type="button"
            className="btn btn-small"
            disabled={busy}
            onClick={() =>
              void change(t("Delete the release push key? The tool using it can no longer send releases."), async () => {
                await api.deleteReleasePushKey();
                return null;
              })
            }
          >
            {t("Delete")}
          </button>
        ) : null}
      </div>
    </>
  );
}
