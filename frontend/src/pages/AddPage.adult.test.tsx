import { fireEvent, render, screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import { api } from "../api";
import AddPage from "./AddPage";

vi.mock("../components", async (load) => ({
  ...(await load<typeof import("../components")>()),
  useApp: () => ({ health: null, refreshJobs: vi.fn() }),
}));
vi.mock("../components/ComicResults", () => ({ ComicResults: () => null }));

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
