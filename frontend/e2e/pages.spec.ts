import { test, expect } from "@playwright/test";
import { gotoApp, markConfigured } from "./helpers";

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

  test("scan page offers the scan entry point", async ({ page }) => {
    await gotoApp(page, "/scan");

    await expect(page.getByText("Scan for Duplicates").first()).toBeVisible();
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
