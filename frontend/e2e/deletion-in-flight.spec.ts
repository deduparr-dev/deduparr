import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

import { getPendingSets, gotoApp, markConfigured, seedDuplicateSets, uniqueTitle } from "./helpers";

/** Two pending sets, found by their own files */
async function seedTwoSets(request: APIRequestContext) {
  await markConfigured(request);
  const seeded = await seedDuplicateSets(request, [
    uniqueTitle("In Flight"),
    uniqueTitle("Waiting"),
  ]);
  const pending = await getPendingSets(request);
  return seeded.map(({ keep }) => {
    const set = pending.find((s) => s.files.some((file) => file.file_path === keep));
    expect(set).toBeTruthy();
    return set!;
  });
}

/** Requests to url wait until release is called, so a deletion stays in flight meanwhile */
async function holdRequests(page: Page, url: string) {
  let release!: () => void;
  const released = new Promise<void>((resolve) => (release = resolve));
  await page.route(url, async (route) => {
    await released;
    await route.continue();
  });
  return release;
}

test("a set's deletion in flight shows its spinner on that set and blocks every other control", async ({
  page,
  request,
}) => {
  const [deleted, waiting] = await seedTwoSets(request);
  const deletedCard = page.getByTestId(`duplicate-set-${deleted.id}`);
  const waitingCard = page.getByTestId(`duplicate-set-${waiting.id}`);
  const waitingDelete = waitingCard.getByRole("button", { name: "Delete Duplicates" });
  const waitingExpand = waitingCard.getByRole("button", { name: waiting.title });
  const deleteAll = page.getByTestId("delete-all");
  const spinner = page.getByText("Processing deletion...");
  const release = await holdRequests(page, "**/api/scan/duplicates/*/delete");

  await gotoApp(page, "/scan");
  // Expanded first, so its keep toggles are on screen during the deletion
  await waitingExpand.click();
  const keepToggles = waitingCard.getByRole("button", { name: /^(Keep|Delete)$/ });
  await expect(keepToggles).toHaveCount(2);

  await deletedCard.getByRole("button", { name: "Delete Duplicates" }).click();
  await deletedCard.getByRole("button", { name: "Test Deletion (Dry Run)" }).click();

  await expect(spinner).toHaveCount(1);
  await expect(deletedCard.getByText("Processing deletion...")).toBeVisible();
  // Every other set's controls and Delete All wait for it
  await expect(waitingDelete).toBeDisabled();
  await expect(waitingExpand).toBeDisabled();
  for (const toggle of await keepToggles.all()) {
    await expect(toggle).toBeDisabled();
  }
  await expect(deleteAll).toBeDisabled();

  release();

  // Exact, as the toast's screen reader announcement repeats the title
  await expect(page.getByText("Dry Run Complete", { exact: true })).toBeVisible();
  await expect(spinner).toHaveCount(0);
  await expect(waitingDelete).toBeEnabled();
  await expect(waitingExpand).toBeEnabled();
  await expect(deleteAll).toBeEnabled();
});

test("Delete All in flight blocks every set until it settles", async ({ page, request }) => {
  const [, waiting] = await seedTwoSets(request);
  const waitingCard = page.getByTestId(`duplicate-set-${waiting.id}`);
  const waitingDelete = waitingCard.getByRole("button", { name: "Delete Duplicates" });
  const waitingExpand = waitingCard.getByRole("button", { name: waiting.title });
  const release = await holdRequests(page, "**/api/scan/duplicates/delete-all");

  await gotoApp(page, "/scan");
  await waitingExpand.click();
  const keepToggles = waitingCard.getByRole("button", { name: /^(Keep|Delete)$/ });
  await expect(keepToggles).toHaveCount(2);

  await page.getByTestId("delete-all").click();
  await page
    .getByTestId("delete-confirm-all")
    .getByRole("button", { name: "Test Deletion (Dry Run)" })
    .click();

  await expect(waitingDelete).toBeDisabled();
  await expect(waitingExpand).toBeDisabled();
  for (const toggle of await keepToggles.all()) {
    await expect(toggle).toBeDisabled();
  }

  release();

  await expect(page.getByText("Dry Run Complete", { exact: true })).toBeVisible();
  await expect(waitingDelete).toBeEnabled();
  await expect(waitingExpand).toBeEnabled();
});
