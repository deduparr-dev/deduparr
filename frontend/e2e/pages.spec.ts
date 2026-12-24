import { test, expect } from "@playwright/test";
import { getPendingSets, gotoApp, markConfigured, seedDuplicateSets, uniqueTitle } from "./helpers";

test.describe("pages", () => {
  test.beforeEach(async ({ request }) => {
    await markConfigured(request);
  });

  test("dashboard renders its activity panels on a fresh install", async ({ page }) => {
    await gotoApp(page, "/");

    await expect(page.getByText("Recent Activity").first()).toBeVisible();
    await expect(page.getByText("Recent Deletions").first()).toBeVisible();
  });

  // They were counted among the newest 1000 sets, which the page loads for its list
  test("the Dashboard shows how many sets the backend counts", async ({ page }) => {
    await page.route("**/api/stats/dashboard", async (route) => {
      const stats = await (await route.fetch()).json();
      await route.fulfill({ json: { ...stats, pending_movies: 1108, pending_episodes: 56 } });
    });
    await page.route("**/api/stats/recent-activity?*", (route) => route.fulfill({ json: [] }));
    await gotoApp(page, "/");

    for (const [title, sets] of [
      ["Movies", "1108"],
      ["TV Shows", "56"],
    ]) {
      const card = page.getByTestId(`stat-${title}`);
      await expect(card).toHaveCount(1);
      await expect(card.getByRole("heading")).toHaveText(sets);
    }
  });

  test("system page reports live component versions from the backend", async ({ page }) => {
    await gotoApp(page, "/system");

    await expect(page.getByText("Component Versions").first()).toBeVisible();
    await expect(page.getByText("Python:").first()).toBeVisible();
    await expect(page.getByText("FastAPI:").first()).toBeVisible();
  });

  // Without its data, Scan said that there were no duplicates, and saving the
  // blank form of Settings cleared what it did not show
  test("a page without its data says so, and can be loaded again", async ({ context }) => {
    await Promise.all(
      [
        // The page, what fails, and what answers the second time if not all of it
        ["/", "/api/stats/*", "/api/stats/dashboard"],
        ["/scan", "/api/config/"],
        ["/scan", "/api/scan/status"],
        ["/scan", "/api/scan/duplicates?*"],
        ["/settings", "/api/config/"],
        ["/settings", "/api/config/scheduler"],
        ["/system", "/api/system/*", "/api/system/app"],
        ["/system", "/api/system/*", "/api/system/info"],
        ["/system", "/api/system/*", "/api/system/logs?*"],
        ["/system", "/api/system/*", "/api/system/version"],
      ].map(async ([path, failing, answered = failing]) => {
        const page = await context.newPage();
        await page.route(`**${failing}`, (route) => route.fulfill({ status: 500 }));
        await page.goto(path);
        const placeholder = page.getByTestId("page-placeholder");
        await expect(placeholder).toHaveText("Loading...");
        // Each request is tried again for seven seconds
        const failed = { timeout: 15_000 };
        await expect(placeholder).toContainText("could not be loaded", failed);

        await page.route(`**${answered}`, (route) => route.continue());
        await placeholder.getByRole("button", { name: "Try Again" }).click();
        await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1, failed);
        await expect(page).toHaveURL(path);
      })
    );
  });

  test("scan page offers the scan entry point", async ({ page }) => {
    await gotoApp(page, "/scan");

    await expect(page.getByText("Scan for Duplicates").first()).toBeVisible();
  });

  // A class whose colour the theme does not define has no CSS, and nothing reports it
  test("Dry Run looks different once it is unticked", async ({ page, request }) => {
    const [{ keep }] = await seedDuplicateSets(request, [uniqueTitle("Ticked")]);
    const pending = await getPendingSets(request);
    const set = pending.find((s) => s.files.some((file) => file.file_path === keep));
    await gotoApp(page, "/scan");
    const card = page.getByTestId(`duplicate-set-${set!.id}`);
    await expect(card).toHaveCount(1);
    await card.getByRole("button", { name: "Delete Duplicates" }).click();

    const dryRun = card.getByRole("checkbox", { name: /dry run/i });
    const fill = () => dryRun.evaluate((box) => getComputedStyle(box).backgroundColor);
    const ticked = await fill();
    await dryRun.uncheck();
    expect(await fill()).not.toBe(ticked);
  });

  test("no page logs an uncaught application error", async ({ page }) => {
    const errors: string[] = [];
    page.on("pageerror", (e) => errors.push(e.message));

    for (const path of ["/", "/scan", "/settings", "/system"]) {
      await gotoApp(page, path);
    }

    expect(errors).toEqual([]);
  });
});
