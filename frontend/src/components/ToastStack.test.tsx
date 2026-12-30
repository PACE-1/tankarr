import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ToastStack } from "../components";

afterEach(cleanup);

it("announces messages and lets the reader close each one", () => {
  const dismiss = vi.fn();
  render(<ToastStack onDismiss={dismiss} toasts={[
    { id: 1, kind: "success", text: "Saved" },
    { id: 2, kind: "error", text: "Not saved" },
  ]} />);
  expect(screen.getByRole("status").textContent).toBe("Saved");
  expect(screen.getByRole("alert").textContent).toBe("Not saved");
  fireEvent.click(screen.getAllByRole("button", { name: "Close message" })[1]);
  expect(dismiss).toHaveBeenCalledExactlyOnceWith(2);
});
