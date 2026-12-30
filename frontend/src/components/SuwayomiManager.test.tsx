import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import type { SuwayomiExtension, SuwayomiRuntimeStatus } from "../types";
import { SuwayomiManager } from "./SuwayomiManager";

const extension: SuwayomiExtension = {
  pkg_name: "fixture.extension", name: "Example source", language: "en", version: "1.0",
  nsfw: false, installed: true, has_update: true, obsolete: false, icon_url: null,
};

beforeEach(() => {
  vi.spyOn(api, "suwayomiStatus").mockResolvedValue({ managed: true, installed: true, running: true, ready: true } as SuwayomiRuntimeStatus);
  vi.spyOn(api, "suwayomiLanguages").mockResolvedValue({ languages: [] } as never);
  vi.spyOn(api, "suwayomiExtensions").mockResolvedValue({ extensions: [extension] } as never);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("updates an installed extension instead of uninstalling it", async () => {
  const set = vi.spyOn(api, "suwayomiSetExtension").mockResolvedValue({ pkg_name: extension.pkg_name, installed: true, has_update: false } as never);
  render(<SuwayomiManager mode="managed" languages={["en"]} />);
  fireEvent.click(await screen.findByRole("button", { name: "Update" }));
  await waitFor(() => expect(set).toHaveBeenCalledExactlyOnceWith("fixture.extension", true));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Update" })).toBeNull());
  expect(screen.getByRole("button", { name: "Remove" })).toBeTruthy();
});

it("removes an extension with its own button, after a confirmation", async () => {
  const set = vi.spyOn(api, "suwayomiSetExtension").mockResolvedValue({ pkg_name: extension.pkg_name, installed: false, has_update: false } as never);
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  render(<SuwayomiManager mode="managed" languages={["en"]} />);
  fireEvent.click(await screen.findByRole("button", { name: "Remove" }));
  expect(set).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(set).toHaveBeenCalledExactlyOnceWith("fixture.extension", false));
  expect(await screen.findByRole("button", { name: "Install" })).toBeTruthy();
});
