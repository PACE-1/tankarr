import { expect, it } from "vitest";
import { titleNamesYear } from "./workYears";

it("knows when a title already ends with its year", () => {
  expect(titleNamesYear("Secret Wars (2015)", "2015")).toBe(true);
  expect(titleNamesYear("Secret Wars (2015, Panini)", "2015")).toBe(true);
  expect(titleNamesYear("Secret Wars (2015)", "1984")).toBe(false);
  expect(titleNamesYear("Blade Runner 2019", "2019")).toBe(false);
  expect(titleNamesYear("Secret Wars", "2015")).toBe(false);
});
