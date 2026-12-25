import { type KeyboardEvent, type ReactNode, useId, useLayoutEffect, useRef } from "react";
import { t } from "../i18n";

const controls = (item: Element) => [...item.querySelectorAll<HTMLElement>("a[href], button")];

/**
 * A row of items that Tab enters once: it reaches the controls of one item, and
 * the arrow keys move to the same control of its neighbours.
 */
export function ArrowRow({ label, className, children }: { label: string; className: string; children: ReactNode }) {
  const row = useRef<HTMLUListElement>(null);
  const active = useRef(0);
  const hint = useId();

  const mark = () => {
    const items = [...(row.current?.children ?? [])];
    active.current = Math.min(active.current, Math.max(0, items.length - 1));
    items.forEach((item, index) => {
      for (const control of controls(item)) control.tabIndex = index === active.current ? 0 : -1;
    });
  };
  // After every render: items come, go and change their button.
  useLayoutEffect(mark);

  const itemOf = (target: EventTarget) =>
    [...(row.current?.children ?? [])].findIndex((item) => item.contains(target as Node));

  const move = (event: KeyboardEvent) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const items = [...(row.current?.children ?? [])];
    const from = itemOf(event.target);
    const to = { ArrowRight: from + 1, ArrowLeft: from - 1, Home: 0, End: items.length - 1 }[event.key];
    if (from < 0 || to === undefined) return;
    event.preventDefault();
    if (!items[to]) return;
    const kind = controls(items[from]).indexOf(event.target as HTMLElement);
    const targets = controls(items[to]);
    (targets[kind] ?? targets[0])?.focus();
  };

  return (
    <>
      <ul
        ref={row}
        className={className}
        aria-label={label}
        aria-describedby={hint}
        onKeyDown={move}
        onFocus={(event) => {
          active.current = Math.max(0, itemOf(event.target));
          mark();
        }}
      >
        {children}
      </ul>
      <p id={hint} className="arrow-row-hint muted small">{t("Left and right arrow keys move along the row.")}</p>
    </>
  );
}
