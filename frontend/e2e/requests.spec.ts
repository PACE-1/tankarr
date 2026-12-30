import { expect, test, type Page } from "@playwright/test";

const asked = (extra = {}) => ({
  id: 5, title_id: "mb:1", title: "A Long Requested Title That Must Not Widen the Page", cover_url: null,
  authors: ["Example Author"], work_type: "Manga", year: 2020, scope: "volumes", volumes: [1, 2, 3], language: "en",
  note: "A".repeat(200), state: "pending", removed: false, open: true, reason: "", library_manga_id: null,
  created_at: "2026-01-01T00:00:00Z", decided_at: null, ...extra,
});

async function fits(page: Page) {
  const sizes = await page.locator(".content").evaluate(element => ({ width: element.clientWidth, scroll: element.scrollWidth }));
  expect(sizes.scroll).toBeLessThanOrEqual(sizes.width + 1);
}

test("requests on a phone: a requester asks from the keyboard and sees the answer", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  await page.route("**/api/auth/status", route => route.fulfill({
    json: { configured: true, method: "forms", authenticated: true, username: "reader", role: "requester" },
  }));
  await page.route(/\/api\/search\?/, route => route.fulfill({ json: {
    results: [{ id: "mb:1", external_id: "1", title: asked().title, authors: [], description: "A tale. ".repeat(40), cover_url: null, in_library: false, library_manga_id: null, title_state: null, volume_count: 9 }],
    errors: [], releases: [], release_matches: {},
  } }));
  let sent: unknown = null;
  await page.route(/\/api\/requests$/, async route => {
    if (route.request().method() === "POST") {
      sent = route.request().postDataJSON();
      await route.fulfill({ status: 201, json: asked() });
    } else await route.fulfill({ json: { requests: [asked(), asked({ id: 6, state: "declined", open: false, reason: "Too long ".repeat(20) })] } });
  });
  await page.route("**/api/requests/options", route => route.fulfill({ json: {
    languages: ["en"], default_language: "en", discovery_enabled: false, quota: { limit: 5, unit: "volumes", days: 30, left: 2 },
  } }));
  await page.route("**/api/notifications", route => route.fulfill({ json: {
    enabled: true, ntfy_server: "https://ntfy.example",
    channels: ["ntfy", "discord"].map(channel => ({ channel, configured: true, hint: "\u20261234", events: ["approved"] })),
  } }));
  await page.goto("/#/add?q=long");
  await page.getByRole("button", { name: /^Request A Long/ }).focus();
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: /Single volumes/ }).focus();
  await page.keyboard.press("Space");
  await dialog.getByRole("textbox", { name: "Volumes" }).fill("1-3");
  await page.screenshot({ path: test.info().outputPath("request-dialog-phone.png") });
  await dialog.getByRole("button", { name: "Send request" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByText("Requested", { exact: true })).toBeVisible();
  expect(sent).toMatchObject({ title_id: "mb:1", scope: "volumes", volumes: [1, 2, 3] });
  await fits(page);

  await page.getByRole("button", { name: "Open navigation" }).click();
  await page.getByRole("dialog", { name: "Navigation" }).getByRole("link", { name: "My requests" }).click();
  await expect(page.getByText(/Answer: Too long/)).toBeVisible();
  await expect(page.getByText(/You can still request 2 of 5 volumes/)).toBeVisible();
  await expect(page.getByRole("form", { name: "Discord" }).getByRole("button", { name: "Send test" })).toBeVisible();
  await fits(page);
  await page.screenshot({ path: test.info().outputPath("my-requests-phone.png") });
});

test("requests on a phone: an administrator approves and declines", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  const group = {
    title_id: "mb:1", external_id: "1", title: asked().title, cover_url: null, authors: ["Example Author"], work_type: "Manga",
    year: 2020, volume_count: 9, library_manga_id: null, monitor_mode: "none", volumes: [1, 2, 3],
    requests: [{ ...asked(), username: "reader-with-a-rather-long-name@example.org" }],
  };
  let open = [group, { ...group, external_id: "2", title_id: "mb:2", title: "Second Title" }];
  const answers: string[] = [];
  await page.route("**/api/requests/queue", route => route.fulfill({ json: { open, answered: [] } }));
  await page.route(/\/api\/requests\/queue\/\d+\/\w+$/, async route => {
    const [id, verb] = new URL(route.request().url()).pathname.split("/").slice(-2);
    answers.push(`${verb} ${id}`);
    open = open.filter(item => item.external_id !== id);
    await route.fulfill({ json: { library_manga_id: "browser-000", declined: 1 } });
  });
  await page.route(/\/api\/manga\/mb[^/]*\/preview/, route => route.fulfill({ json: { volume_count: 9, status: "ongoing" } }));
  await page.goto("/#/requests");
  await expect(page.getByRole("list", { name: "Open requests" })).toBeVisible();
  await fits(page);
  await page.screenshot({ path: test.info().outputPath("requests-phone.png") });
  await page.getByRole("button", { name: /^Approve A Long/ }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Approve", exact: true }).click();
  await expect(page.getByRole("button", { name: /^Approve A Long/ })).toHaveCount(0);
  await page.getByRole("button", { name: "Decline Second Title" }).click();
  await page.getByRole("dialog").getByRole("textbox").fill("Not now");
  await page.getByRole("dialog").getByRole("button", { name: "Decline", exact: true }).click();
  await expect(page.getByText("No open requests")).toBeVisible();
  expect(answers).toEqual(["approve 1", "decline 2"]);
});

for (const [device, width, height] of [["phone", 360, 740], ["desktop", 1280, 800]] as const) {
  test(`requests on a ${device}: a requester finds and asks for a comic`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await page.route("**/api/auth/status", route => route.fulfill({
      json: { configured: true, method: "forms", authenticated: true, username: "reader", role: "requester" },
    }));
    await page.route(/\/api\/search\?/, route => route.fulfill({ json: { results: [], errors: [], releases: [], release_matches: {} } }));
    const run = {
      id: "1", title_id: "cv:1", external_id: "cv:1", title: "A Long Comic Title That Must Not Widen the Page (2015)", year: 2015,
      asked_year: null, publisher: "Example Press", issue_count: 9, numbered_from_one: true, collected: false,
      description: "Worlds collide. ".repeat(40), cover_url: null, library_manga_id: null, shares_title: false,
      content_rating: null, title_state: null,
    };
    await page.route(/\/api\/search\/comics\?/, route => route.fulfill({ json: { results: [run], hidden_adult: 1 } }));
    await page.route("**/api/requests/options", route => route.fulfill({ json: {
      languages: ["en"], default_language: "en", discovery_enabled: false, comics: true, quota: { limit: 5, unit: "titles", days: 30, left: 2 },
    } }));
    let sent: unknown = null;
    await page.route(/\/api\/requests$/, async route => {
      sent = route.request().postDataJSON();
      await route.fulfill({ status: 201, json: asked({ title_id: "cv:1", title: run.title, work_type: "Comic", scope: "all", volumes: [] }) });
    });
    await page.goto("/#/add?q=long");
    await expect(page.getByText("Example Press · 9 issues")).toBeVisible();
    await expect(page.getByRole("checkbox", { name: "Show adult comics" })).toBeVisible();
    await fits(page);
    await page.screenshot({ path: test.info().outputPath(`comic-search-${device}.png`) });
    await page.getByRole("button", { name: /^Request A Long/ }).click();
    const send = page.getByRole("dialog").getByRole("button", { name: "Send request" });
    await expect(send).toBeInViewport();
    await page.screenshot({ path: test.info().outputPath(`comic-request-${device}.png`) });
    await send.click();
    await expect(page.getByText("Requested", { exact: true })).toBeVisible();
    expect(sent).toMatchObject({ title_id: "cv:1", scope: "all" });
    await fits(page);
  });
}
