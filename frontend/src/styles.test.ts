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
