import { expect, test } from "@playwright/test";

const title = (number: number, extra = {}) => ({
  id: `mb:${number}`, external_id: String(number), title: `A Long Discovered Title That Must Not Widen the Page ${number}`,
  work_type: "Manga", status: "ongoing", authors: ["Example Author"], genres: ["action"], description: "A tale. ".repeat(60),
  cover_url: null, rating: 8.1, in_library: false, library_manga_id: null, ...extra,
});
const list = (from: number) => ({ results: Array.from({ length: 12 }, (_, index) => title(from + index)), unavailable: [] });

test("discover on a phone: rows scroll inside the page and a title opens from the keyboard", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  await page.route("**/api/system/health", async route => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), discovery_enabled: true } });
  });
  await page.route(/\/api\/discover\/(trending|popular|upcoming|genres\/\w+)$/, route => route.fulfill({ json: list(100) }));
  await page.route("**/api/recommendations", route => route.fulfill({ json: {
    results: [title(400, { because: [{ manga_id: "browser-000", title: "A Series Whose Name Is Also Rather Long For a Card" }] }), title(401, { because: [{ manga_id: "browser-000", title: "Another" }] })],
    unavailable: [],
  } }));
  await page.route("**/api/recommendations/dismissed/**", route => route.fulfill({ status: 204 }));
  await page.route(/\/api\/discover\/titles\/[^/]+$/, route => route.fulfill({ json: {
    ...title(100), creators: [{ name: "Example Author", role: "writer" }], publishers: [{ name: "Example Press", type: "English" }],
    external_sources: [], relations: [title(200, { relation: "sequel" })],
    volumes: Array.from({ length: 30 }, (_, index) => ({ language: "en", edition: "", publisher: "Example Press", number: String(index + 1), release_date: "2026-01-02" })),
  } }));
  await page.route(/\/api\/discover\/titles\/[^/]+\/similar$/, route => route.fulfill({ json: list(300) }));

  const fits = async () => {
    const sizes = await page.locator(".content").evaluate(element => ({ width: element.clientWidth, scroll: element.scrollWidth }));
    expect(sizes.scroll).toBeLessThanOrEqual(sizes.width + 1);
  };

  await page.goto("/");
  await page.getByRole("button", { name: "Open navigation" }).click();
  await page.getByRole("dialog", { name: "Navigation" }).getByRole("link", { name: "Discover", exact: true }).click();
  const trending = page.getByRole("list", { name: "Trending" });
  await expect(trending.getByRole("listitem")).toHaveCount(12);
  await expect(page.getByRole("list", { name: "By genre" })).toBeVisible();
  await fits();
  await page.screenshot({ path: test.info().outputPath("discover-phone.png") });

  const suggested = page.getByRole("list", { name: "Because you read" });
  await suggested.getByRole("button", { name: /^Do not suggest .* 400$/ }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button", { name: "Undo" })).toBeFocused();
  await expect(suggested.getByRole("listitem")).toHaveCount(1);
  await page.keyboard.press("Enter");
  await expect(suggested.getByRole("listitem")).toHaveCount(2);
  await expect(page.getByRole("heading", { name: "Because you read" })).toBeFocused();

  // Tab reaches the row once; the arrow keys move along it.
  await trending.getByRole("link").first().focus();
  for (let step = 0; step < 8; step += 1) await page.keyboard.press("ArrowRight");
  await expect(trending.getByRole("link").nth(8)).toBeFocused();
  await expect(page.locator("[data-row=trending]").getByText("Left and right arrow keys move along the row.")).toBeVisible();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(trending.locator(":focus")).toHaveCount(0);
  await page.getByRole("combobox", { name: "Genre" }).selectOption("horror");
  await trending.getByRole("link").nth(8).focus();
  const place = () => page.locator(".content").evaluate(element => [element.scrollTop, element.querySelector("[data-row=trending] .discover-strip")!.scrollLeft]);
  const before = await place();
  expect(before[1]).toBeGreaterThan(300);
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/#\/discover\/mb%3A108$/);
  await expect(page.getByRole("heading", { level: 1 })).toContainText("100");
  await expect(page.getByText("Volume 30", { exact: true })).toBeVisible();
  await expect(page.getByRole("list", { name: "Similar titles" })).toBeVisible();
  await fits();
  await page.screenshot({ path: test.info().outputPath("title-phone.png") });

  await expect(page.getByRole("link", { name: "Discover", exact: true })).toHaveAttribute("href", "#/discover?genre=horror");
  await page.goBack();
  await expect(page).toHaveURL(/#\/discover\?genre=horror$/);
  await expect(trending.getByRole("link").nth(8)).toBeFocused();
  await expect.poll(place).toEqual(before);
});
