import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import type { ReaderVisionStatus } from "../types";
import { ReaderVisionModel } from "./ReaderVisionModel";

const TESTED = "qwen3-vl:4b-instruct";
const OTHER = "example-vision:2b";

function visionStatus(changes: Partial<ReaderVisionStatus> = {}): ReaderVisionStatus {
  return {
    configured: true,
    reachable: true,
    model: TESTED,
    installed: false,
    models: [
      { model: TESTED, tested: true, installed: false },
      { model: OTHER, tested: false, installed: false },
    ],
    download: null,
    ...changes,
  };
}

function row(model: string) {
  return within(screen.getByText(model).parentElement!);
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("renders nothing without a model server address", async () => {
  const read = vi.spyOn(api, "readerVision").mockResolvedValue(
    visionStatus({ configured: false, reachable: false, model: "", models: [] }),
  );
  const { container } = render(<ReaderVisionModel />);
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  await act(async () => {});
  expect(container.textContent).toBe("");
});

it("reports an unreachable model server in one line", async () => {
  vi.spyOn(api, "readerVision").mockResolvedValue(visionStatus({ reachable: false }));
  const { container } = render(<ReaderVisionModel />);
  await screen.findByText("Model server unreachable");
  expect(container.textContent).toBe("Model server unreachable");
  expect(screen.queryByRole("button")).toBeNull();
});

it("downloads the tested model when it is not installed", async () => {
  vi.spyOn(api, "readerVision").mockResolvedValue(visionStatus());
  const download = vi.spyOn(api, "downloadReaderVisionModel").mockResolvedValue(
    visionStatus({ download: { model: TESTED, status: "downloading", completed: 0, total: 0 } }),
  );
  render(<ReaderVisionModel />);
  await screen.findByText(TESTED);
  expect(row(TESTED).getByText("Tested")).toBeTruthy();
  expect(row(OTHER).getByText("Not tested")).toBeTruthy();
  expect(screen.getByText("The configured model is not installed on the model server")).toBeTruthy();

  fireEvent.click(row(TESTED).getByRole("button", { name: "Download" }));

  await waitFor(() => expect(download).toHaveBeenCalledTimes(1));
  expect(download).toHaveBeenCalledWith(TESTED);
  expect(await row(TESTED).findByText("Downloading…")).toBeTruthy();
});

it("shows the percentage and disables the buttons while a model downloads", async () => {
  vi.spyOn(api, "readerVision").mockResolvedValue(
    visionStatus({ download: { model: TESTED, status: "downloading", completed: 42, total: 100 } }),
  );
  render(<ReaderVisionModel />);
  await screen.findByText(TESTED);
  expect(row(TESTED).getByText("42%")).toBeTruthy();
  expect(row(TESTED).queryByRole("button")).toBeNull();
  const buttons = screen.getAllByRole("button", { name: "Download" }) as HTMLButtonElement[];
  expect(buttons).toHaveLength(1);
  expect(buttons.every((button) => button.disabled)).toBe(true);
});

it("polls every three seconds until the download ends, and offers a retry after a failure", async () => {
  vi.useFakeTimers();
  const read = vi.spyOn(api, "readerVision")
    .mockResolvedValueOnce(visionStatus({ download: { model: OTHER, status: "downloading", completed: 1, total: 4 } }))
    .mockResolvedValueOnce(visionStatus({ download: { model: OTHER, status: "failed", completed: 1, total: 4 } }))
    .mockResolvedValue(visionStatus());
  render(<ReaderVisionModel />);
  await act(async () => {});
  expect(row(OTHER).getByText("25%")).toBeTruthy();

  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(read).toHaveBeenCalledTimes(2);
  expect(row(OTHER).getByText("Download failed")).toBeTruthy();
  expect((row(OTHER).getByRole("button", { name: "Download" }) as HTMLButtonElement).disabled).toBe(false);

  await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
  expect(read).toHaveBeenCalledTimes(2);
});

it("confirms an installed model and lists a configured model that is not suggested", async () => {
  const custom = "custom-vision:1b";
  vi.spyOn(api, "readerVision").mockResolvedValueOnce(
    visionStatus({ model: custom, download: { model: custom, status: "done", completed: 4, total: 4 } }),
  );
  render(<ReaderVisionModel />);
  await screen.findByText(custom);
  expect(row(custom).getByText("Not tested")).toBeTruthy();
  expect(row(custom).getByText("Installed")).toBeTruthy();
  expect(screen.getByText("Vision model ready")).toBeTruthy();
  expect(screen.getAllByRole("button", { name: "Download" })).toHaveLength(2);
});
