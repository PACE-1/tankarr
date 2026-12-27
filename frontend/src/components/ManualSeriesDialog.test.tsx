import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { request } from "../api";
import { ManualSeriesDialog } from "./ManualSeriesDialog";

vi.mock("../api", async (original) => ({
  ...(await original<typeof import("../api")>()),
  request: vi.fn(),
}));
vi.mock("../components", async (original) => ({
  ...(await original<typeof import("../components")>()),
  useAppActions: () => ({ notify: vi.fn() }),
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("adds a comic by issue once title and count are given", async () => {
  vi.mocked(request).mockResolvedValue({ id: "local-1", title: "Example Heroes" } as never);
  const onAdded = vi.fn(async () => undefined);
  render(<ManualSeriesDialog initialTitle="Example Heroes" language="en" onClose={() => undefined} onAdded={onAdded} />);

  const submit = screen.getByRole("button", { name: /Add to library/ });
  expect(submit).toHaveProperty("disabled", true);
  fireEvent.change(screen.getByLabelText("Number of issues"), { target: { value: "0" } });
  expect(submit).toHaveProperty("disabled", true);
  fireEvent.change(screen.getByLabelText("Number of issues"), { target: { value: "15" } });
  fireEvent.change(screen.getByLabelText("Authors"), { target: { value: "One Writer, , Another" } });
  fireEvent.change(screen.getByLabelText("First year"), { target: { value: "2024" } });
  fireEvent.click(submit);

  await waitFor(() => expect(onAdded).toHaveBeenCalledWith("local-1"));
  const [path, options] = vi.mocked(request).mock.calls[0];
  expect(path).toBe("/api/manga/manual");
  expect(JSON.parse(String(options?.body))).toEqual({
    title: "Example Heroes",
    authors: ["One Writer", "Another"],
    year: 2024,
    work_type: "Comic",
    original_language: "en",
    language: "en",
    expected_unit: "issues",
    expected_book_count: 15,
    status: "continuing",
  });
});
