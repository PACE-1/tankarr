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

const color = (name: string) => new RegExp(`--${name}: (#[0-9a-f]{6});`).exec(css)![1];
function luminance(hex: string) {
  const [r, g, b] = [1, 3, 5].map((at) => {
    const value = parseInt(hex.slice(at, at + 2), 16) / 255;
    return value <= 0.03928 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function contrast(first: string, second: string) {
  const [dark, light] = [luminance(first), luminance(second)].sort((a, b) => a - b);
  return (light + 0.05) / (dark + 0.05);
}

it("keeps text readable: at least 4.5:1 against its background", () => {
  for (const background of ["accent-strong", "accent-strong-hover", "danger-strong"]) {
    expect(contrast("#ffffff", color(background)), background).toBeGreaterThanOrEqual(4.5);
  }
  for (const background of ["bg", "bg-panel", "bg-elevated", "bg-hover"]) {
    expect(contrast(color("accent-text"), color(background)), background).toBeGreaterThanOrEqual(4.5);
  }
  const badge = /\n\.nav-badge \{[^}]*background: (#\w{6});\s*color: (#\w{6});/.exec(css)!;
  expect(contrast(badge[1], badge[2])).toBeGreaterThanOrEqual(4.5);
  expect(css).toMatch(/\n\.btn-primary \{\s*background: var\(--accent-strong\);/);
  expect(css).toMatch(/\.calendar-today > time \{\s*color: var\(--accent-text\);/);
  // The plain accent is for borders, dots and bars, not for text.
  expect(css).not.toMatch(/\n\s+color: var\(--accent(-hover)?\);/);
});
