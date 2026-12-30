import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { api } from "../api";
import AddPage from "./AddPage";

const { navigate } = vi.hoisted(() => ({ navigate: vi.fn() }));
vi.mock("../components", async (load) => ({
  ...(await load<typeof import("../components")>()),
  useApp: () => ({ health: { search_languages: ["en"], default_language: "en" }, refreshJobs: vi.fn(), notify: vi.fn() }),
  navigate,
}));
vi.mock("../components/ComicResults", () => ({ ComicResults: () => null }));

afterEach(() => { cleanup(); vi.restoreAllMocks(); navigate.mockReset(); });

const work = (id: string, title: string, content_rating: string) => ({ id, title, content_rating, authors: [] });

test("adult works stay hidden until asked for", async () => {
  const works = [work("mb:1", "Everyday Tale", "safe"), work("mb:2", "Explicit Tale", "pornographic")];
  vi.spyOn(api, "search").mockResolvedValue({ works, results: works, errors: [] } as never);
  render(<AddPage initialQuery="tale" />);
  await screen.findByRole("heading", { name: "Everyday Tale" });
  expect(screen.queryByRole("heading", { name: "Explicit Tale" })).toBeNull();
  fireEvent.click(screen.getByLabelText("Show adult content"));
  expect(screen.getByRole("heading", { name: "Explicit Tale" })).toBeTruthy();
});

test.each([["closed", false], ["left open", true]])("a title added after its dialog was %s opens the series: %s", async (_name, opens) => {
  const works = [work("mb:1", "Everyday Tale", "safe")];
  vi.spyOn(api, "search").mockResolvedValue({ works, results: works, errors: [] } as never);
  vi.spyOn(api, "previewManga").mockResolvedValue({ status: "ended" } as never);
  let finish: (value: never) => void = () => {};
  const adding = vi.spyOn(api, "addManga").mockReturnValue(new Promise((resolve) => { finish = resolve; }));
  render(<AddPage initialQuery="tale" />);
  fireEvent.click(await screen.findByRole("button", { name: "Add" }));
  const save = await screen.findByRole("button", { name: "Add to library" });
  await waitFor(() => expect((save as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(save);
  expect(adding).toHaveBeenCalled();
  if (!opens) fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await act(async () => finish({ id: "added" } as never));
  expect(navigate.mock.calls).toEqual(opens ? [["/series/added"]] : []);
});
