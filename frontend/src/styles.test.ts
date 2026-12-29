import { expect, it } from "vitest";
import css from "./styles.css?raw";

function zIndex(selector: string) {
  return Number(new RegExp(`\\n\\${selector} \\{[^}]*z-index: (\\d+)`).exec(css)?.[1]);
}

it("shows messages above dialogs", () => {
  expect(zIndex(".modal-backdrop")).toBeGreaterThan(0);
  expect(zIndex(".toast-stack")).toBeGreaterThan(zIndex(".modal-backdrop"));
});

it("never selects a cell by its label, which is translated", () => {
  expect(css).toContain(".history-table td.history-series");
  expect(css).not.toContain("[data-label=");
});

it("asks for dark native controls, which WebKit otherwise draws light", () => {
  expect(/\n:root \{[^}]*color-scheme: dark;/.exec(css)).not.toBeNull();
});

it("keeps the reader's view menu at 16px on phones, so iOS does not zoom into it", () => {
  const phone = css.slice(css.indexOf("@media (max-width: 720px) {"));
  expect(phone.slice(0, phone.indexOf("\n}\n"))).toMatch(/select\.reader-tool \{\s*font-size: 16px;/);
});
