import fs from "fs";

import { expect, test } from "@playwright/test";

import { getPendingSets, gotoApp, markConfigured, seedDuplicateSets, uniqueTitle } from "./helpers";

test.describe("delete all duplicates", () => {
  test.beforeEach(async ({ request }) => {
    await markConfigured(request);
  });

  test("the button is absent while nothing is pending", async ({ page, request }) => {
    test.skip((await getPendingSets(request)).length > 0, "a pending set already exists");

    await gotoApp(page, "/scan");

    await expect(page.getByTestId("delete-all")).toHaveCount(0);
  });

  test("a dry run reports every pending set without deleting anything", async ({
    page,
    request,
  }) => {
    const [{ keep, drop }] = await seedDuplicateSets(request, [uniqueTitle("Delete All Movie")]);
    const pendingBefore = await getPendingSets(request);
    expect(pendingBefore.length).toBeGreaterThan(0);

    await gotoApp(page, "/scan");

    const deleteAll = page.getByTestId("delete-all");
    // Exactly one bulk control, whatever the number of pending sets. The count
    // it shows comes from the page's own cached query, so it is not asserted
    // against a number read separately from the API.
    await expect(deleteAll).toHaveCount(1);
    await expect(deleteAll).toHaveText(/Delete All \(\d+\)/);
    await deleteAll.click();

    // Dry run is pre-selected, so the destructive action is never the default
    const dryRun = page.locator("#dry-run-all");
    await expect(dryRun).toBeChecked();
    const confirm = page.getByRole("button", { name: "Test Deletion (Dry Run)" });
    await expect(confirm).toBeVisible();

    await confirm.click();

    // Exact, as the toast's screen reader announcement repeats the title
    await expect(page.getByText("Dry Run Complete", { exact: true })).toBeVisible();
    expect(fs.existsSync(keep)).toBe(true);
    expect(fs.existsSync(drop)).toBe(true);
    expect(await getPendingSets(request)).toHaveLength(pendingBefore.length);
    // and the files are both still there
    expect(fs.existsSync(keep)).toBe(true);
  });

  test("cancelling closes the confirmation", async ({ page, request }) => {
    await seedDuplicateSets(request, [uniqueTitle("Cancel Movie")]);

    await gotoApp(page, "/scan");
    await expect(page.getByTestId("delete-all")).toHaveCount(1);
    await page.getByTestId("delete-all").click();

    const panel = page.getByTestId("delete-confirm-all");
    await expect(panel).toBeVisible();

    await panel.getByRole("button", { name: "Cancel" }).click();

    await expect(panel).toHaveCount(0);
  });
});
