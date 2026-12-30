import { useEffect, useRef, type MouseEvent, type ReactNode } from "react";
import { Icon } from "../components";
import { t } from "../i18n";

/** The "More" button of a toolbar: the actions that are not needed every day. */
export default function ActionMenu({ children }: { children: ReactNode }) {
  const menu = useRef<HTMLDetailsElement>(null);
  const button = useRef<HTMLElement>(null);
  useEffect(() => {
    const outside = (event: Event) => {
      if (menu.current?.open && !menu.current.contains(event.target as Node)) menu.current.open = false;
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
    };
  }, []);
  // Back to the button first: a dialog that opens now returns the focus there
  // when it closes, not to an entry of a closed menu.
  const close = () => {
    button.current?.focus();
    if (menu.current) menu.current.open = false;
  };
  const chosen = (event: MouseEvent) => {
    if ((event.target as Element).closest("button, a")) close();
  };
  return (
    <details ref={menu} className="row-menu action-menu" onKeyDown={(event) => {
      if (event.key !== "Escape" || !menu.current?.open) return;
      event.stopPropagation();
      close();
    }}>
      <summary ref={button} className="btn">{t("More")} <Icon name="chevronDown" size={14} /></summary>
      <div className="row-menu-panel" onClickCapture={chosen}>{children}</div>
    </details>
  );
}
