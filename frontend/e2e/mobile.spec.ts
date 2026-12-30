import { expect, test } from "@playwright/test";

for (const width of [360, 390, 768]) {
  test(`mobile ${width}: navigate and add a series with reachable dialog actions`, async ({ page }) => {
    await page.setViewportSize({ width, height: 740 });
    const work = { id: "catalogue-mobile", title: "A Long Series Title That Must Remain Readable on a Small Phone", authors: ["Test Author"], description: "Description ".repeat(80), status: "ended", volume_count: 10, chapter_count: 54, in_library: false, work_type: "Manga" };
    await page.route("**/api/search?*", route => route.fulfill({ json: { works: [work], results: [work], errors: [] } }));
    await page.route("**/api/manga/catalogue-mobile/preview?*", route => route.fulfill({ json: work }));
    let submitted: Record<string, unknown> | undefined;
    await page.route("**/api/manga", route => {
      if (route.request().method() !== "POST") return route.continue();
      submitted = route.request().postDataJSON();
      return route.fulfill({ json: { id: "browser-000", queued: 0 } });
    });
    await page.goto("/");
    await expect(page.locator(".poster-card").first()).toBeVisible();
    await expect(page.locator(".sidebar")).not.toBeVisible();
    await page.getByRole("button", { name: "Open navigation" }).click();
    const menu = page.getByRole("dialog", { name: "Navigation" });
    await expect(menu.getByRole("link", { name: "Settings", exact: true })).toBeVisible();
    await menu.getByRole("link", { name: "Add New", exact: true }).click();
    await expect(menu).not.toBeVisible();
    const search = page.getByRole("searchbox", { name: "Search the catalogue" });
    await search.fill("Test series");
    await search.press("Enter");
    await page.locator(".result-card").getByRole("button", { name: "Add", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: `Add ${work.title}` });
    await expect(dialog.getByLabel("Reading language")).toBeVisible();
    const save = dialog.getByRole("button", { name: "Add to library", exact: true });
    await expect(save).toBeEnabled();
    if (width === 390) await page.screenshot({ path: test.info().outputPath("add-series-phone.png") });
    // Model the space left above an on-screen keyboard.
    await page.setViewportSize({ width, height: 430 });
    await expect(save).toBeInViewport();
    const bounds = await save.boundingBox();
    expect(bounds!.y + bounds!.height).toBeLessThanOrEqual(430);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await save.click();
    await expect(page).toHaveURL(/#\/series\/browser-000$/);
    expect(submitted).toMatchObject({ manga_id: "catalogue-mobile", language: "en", monitor_mode: "all" });
  });
}

test("mobile navigation closes with Escape and restores focus", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/wanted");
  const toggle = page.getByRole("button", { name: "Open navigation" });
  await toggle.click();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Navigation" })).not.toBeVisible();
  await expect(toggle).toBeFocused();
  await toggle.click();
  await page.setViewportSize({ width: 1280, height: 800 });
  await expect(page.getByRole("dialog", { name: "Navigation" })).not.toBeVisible();
  await expect(page.locator(".sidebar")).toBeVisible();
});

test("mobile primary pages keep controls inside the viewport", async ({ page }) => {
  test.setTimeout(90_000);
  await page.setViewportSize({ width: 390, height: 844 });
  for (const route of ["", "series/browser-000", "wanted", "activity", "history", "import", "settings", "settings?tab=translation", "settings?tab=indexers", "settings?tab=reader", "settings?tab=security", "settings?tab=data", "users", "system"]) {
    await page.goto(`/#/${route}`);
    await expect(page.locator(".content .page")).toBeVisible();
    await expect(page.locator(".content .spinner")).toHaveCount(0);
    const sizes = await page.locator(".content").evaluate(element => ({ width: element.clientWidth, scroll: element.scrollWidth }));
    expect(sizes.scroll, route).toBeLessThanOrEqual(sizes.width + 1);
    if (route === "settings") {
      await page.getByRole("combobox", { name: "Settings section", exact: true }).selectOption("translation");
      await expect(page).toHaveURL(/settings\?tab=translation$/);
    }
    await page.screenshot({ path: test.info().outputPath(`${route.replace(/[^a-z0-9-]/gi, "-") || "library"}-phone.png`) });
  }
});

test("mobile: an administrator adds, limits and deletes a user", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/users");
  await page.getByLabel("Username").fill("phone-reader");
  await page.getByLabel("Password", { exact: true }).fill("fixture-password");
  await page.getByRole("button", { name: "Add user" }).click();
  const user = page.getByRole("article", { name: "phone-reader" });
  await user.getByLabel("Content limit").selectOption("suggestive");
  await page.reload();
  await expect(user.getByLabel("Content limit")).toHaveValue("suggestive");
  await page.screenshot({ path: test.info().outputPath("users-phone.png") });
  page.on("dialog", dialog => void dialog.accept());
  await user.getByRole("button", { name: "Delete" }).click();
  await expect(user).toHaveCount(0);
});

test("mobile: the pages of a requester stay inside the viewport", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/auth/status", route => route.fulfill({
    json: { configured: true, method: "forms", authenticated: true, username: "reader", role: "requester" },
  }));
  for (const [route, visible] of [["", "Browser Series 001"], ["series/browser-001", "Nothing to read here yet"], ["bookmarks", "No bookmarks saved"], ["add", "Search the catalogue"], ["requests", "No requests yet"], ["keys", "A key lets one application"]]) {
    await page.goto(`/#/${route}`);
    await expect(page.locator(".content").getByText(visible).first()).toBeVisible();
    await expect(page.getByRole("button", { name: "Open navigation" })).toBeVisible();
    const sizes = await page.locator(".content").evaluate(element => ({ width: element.clientWidth, scroll: element.scrollWidth }));
    expect(sizes.scroll, route).toBeLessThanOrEqual(sizes.width + 1);
    await page.screenshot({ path: test.info().outputPath(`requester-${route.replace(/[^a-z0-9-]/gi, "-") || "library"}-phone.png`) });
  }
});

test("mobile: AniList progress is connected, previewed and started with the keyboard", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const off = { available: true, authorize_url: "https://anilist.co/api/v2/oauth/authorize?client_id=1", connected: false };
  const connected = { ...off, connected: true, name: "Reader", enabled: false, stopped: false, last_sent_at: null, waiting: 0, failed: 0 };
  await page.route("**/api/anilist-progress", route => route.fulfill({
    json: route.request().method() === "PUT" ? { ...connected, enabled: true } : off,
  }));
  await page.route("**/api/anilist-progress/connection", route => route.fulfill({ json: connected }));
  await page.route("**/api/anilist-progress/preview", route => route.fulfill({ json: {
    changes: [{ manga_id: "a", title: "A Long Series Title That Must Remain Readable on a Small Phone", unit: "chapters", before: 3, after: 112 }],
    unchanged: [{ manga_id: "b", title: "Another Series", reason: "not_listed" }],
  } }));
  await page.goto("/#/bookmarks");
  await page.locator(".anilist-progress > summary").focus();
  await page.keyboard.press("Enter");
  await page.getByLabel("Paste the code here").fill("fixture-code");
  await page.keyboard.press("Enter");
  await page.getByRole("button", { name: "Show what would change" }).press("Enter");
  await expect(page.getByText("chapter 3 → 112")).toBeVisible();
  const sizes = await page.locator(".content").evaluate(element => ({ width: element.clientWidth, scroll: element.scrollWidth }));
  expect(sizes.scroll).toBeLessThanOrEqual(sizes.width + 1);
  await page.screenshot({ path: test.info().outputPath("anilist-progress-phone.png") });
  await page.getByRole("button", { name: "Start sending" }).press("Enter");
  await expect(page.getByText("Nothing has been sent yet.")).toBeVisible();
});

for (const width of [320, 360, 390]) {
  test(`mobile ${width}: a wanted item stays readable beside a long action`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    const recovery = { verdict: "exhausted", summary: "Nothing found", channels: [] };
    await page.route("**/api/wanted?*", route => route.fulfill({ json: [{
      manga: { id: "browser-000", title: "Browser Series 000", provider: "catalogue", source_name: null, cover_url: null, preferred_language: "en", monitor_mode: "all" },
      chapters: [{ id: "slot", volume: null, chapter: "12", title: null, provider: "expected", source_name: null, publish_at: null, recovery }],
      unmapped_expected_count: 0, expected_count: 12, expected_source: null,
    }] }));
    await page.goto("/#/wanted");
    const row = page.locator(".wanted-table tr:has(td.col-wanted-item)");
    await expect(row.getByRole("button", { name: /Stop monitoring series/ })).toBeVisible();
    const [item, status, actions, whole] = await Promise.all([".col-wanted-item", ".col-status", ".col-actions"].map(cell => row.locator(cell).boundingBox()).concat(row.boundingBox()));
    const text = await row.locator(".col-wanted-item").evaluate(cell => ({ needed: cell.scrollWidth, shown: cell.clientWidth }));
    await page.screenshot({ path: test.info().outputPath("wanted-phone.png") });
    expect(text.needed).toBeLessThanOrEqual(text.shown + 1);
    expect(item!.x + item!.width).toBeLessThanOrEqual(status!.x + 1);
    expect(status!.y + status!.height).toBeLessThanOrEqual(actions!.y + 1);
    expect(await row.locator(".col-actions").evaluate(cell => cell.scrollWidth - cell.clientWidth)).toBeLessThanOrEqual(1);
    expect(actions!.x + actions!.width).toBeLessThanOrEqual(whole!.x + whole!.width + 1);
  });
}
