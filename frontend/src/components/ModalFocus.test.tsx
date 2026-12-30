import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Modal } from "../components";

// jsdom has no layout, and the dialog only looks at elements that have a box.
beforeEach(() => {
  vi.spyOn(HTMLElement.prototype, "getClientRects").mockReturnValue([{}] as unknown as DOMRectList);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

const form = <Modal title="Edit" onClose={() => {}}><a href="#/help">Help</a><input aria-label="Name" /></Modal>;

it("starts in the first field, not on Close", () => {
  render(form);
  expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "Name" }));
});

it("starts on the dialog when it has no field, so Enter confirms nothing", () => {
  render(<Modal title="Delete" onClose={() => {}} footer={<button type="button">Delete</button>}>Sure?</Modal>);
  expect(document.activeElement).toBe(screen.getByRole("dialog", { name: "Delete" }));
});

it("does not open the keyboard of a touch screen", () => {
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  render(form);
  expect(document.activeElement).toBe(screen.getByRole("dialog", { name: "Edit" }));
});
