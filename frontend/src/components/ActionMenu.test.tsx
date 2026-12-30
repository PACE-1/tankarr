import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import ActionMenu from "./ActionMenu";

afterEach(cleanup);

it("closes after a choice, on Escape and on a press elsewhere, and keeps the focus on its button", () => {
  const audit = vi.fn();
  const { container } = render(<><ActionMenu><button type="button" onClick={audit}>Audit</button></ActionMenu><p>Elsewhere</p></>);
  const menu = container.querySelector("details")!;
  const button = container.querySelector("summary")!;

  menu.open = true;
  fireEvent.click(screen.getByText("Audit"));
  expect(audit).toHaveBeenCalledOnce();
  expect(menu.open).toBe(false);
  expect(document.activeElement).toBe(button);

  menu.open = true;
  fireEvent.keyDown(screen.getByText("Audit"), { key: "Escape" });
  expect(menu.open).toBe(false);

  menu.open = true;
  fireEvent.pointerDown(screen.getByText("Elsewhere"));
  expect(menu.open).toBe(false);
});
