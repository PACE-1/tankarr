import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { Modal } from "../components";
import css from "../styles.css?raw";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

function open(props: { keepsInput?: boolean } = {}) {
  const close = vi.fn();
  render(
    <Modal title="Example" onClose={close} footer={<button type="button" onClick={close}>Cancel</button>} {...props}>
      <input aria-label="Name" />
      <input aria-label="Find" type="search" />
      <button type="button" aria-pressed={false}>Choice</button>
    </Modal>,
  );
  return close;
}
const outside = () => fireEvent.mouseDown(document.querySelector(".modal-backdrop")!);

it("closes an untouched dialog on a click outside, without a question", () => {
  const confirm = vi.spyOn(window, "confirm");
  const close = open();
  fireEvent.change(screen.getByLabelText("Find"), { target: { value: "text" } });
  outside();
  expect(close).toHaveBeenCalledOnce();
  expect(confirm).not.toHaveBeenCalled();
});

it("asks before a click outside or Escape discards what was typed", () => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  const close = open();
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "text" } });
  outside();
  fireEvent.keyDown(window, { key: "Escape" });
  expect(confirm).toHaveBeenCalledTimes(2);
  expect(close).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  outside();
  expect(close).toHaveBeenCalledOnce();
});

it("counts a pressed choice as a change, and does not ask on Cancel", () => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  const close = open();
  fireEvent.click(screen.getByRole("button", { name: "Choice" }));
  outside();
  expect(confirm).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(confirm).toHaveBeenCalledOnce();
  expect(close).toHaveBeenCalledOnce();
});

it("never asks in a dialog without input to keep", () => {
  const confirm = vi.spyOn(window, "confirm");
  const close = open({ keepsInput: false });
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "text" } });
  outside();
  expect(close).toHaveBeenCalledOnce();
  expect(confirm).not.toHaveBeenCalled();
});

it("scrolls the body of a dialog at every width, never its buttons", () => {
  expect(/\n\.modal \{[^}]*flex-direction: column;[^}]*max-height: 100%;/.test(css)).toBe(true);
  expect(/\n\.modal-body \{[^}]*overflow-y: auto;/.test(css)).toBe(true);
});
