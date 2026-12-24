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
