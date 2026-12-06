import { expect, test } from "@playwright/test";

import { getPendingSets, gotoApp, markConfigured, seedDuplicateSets, uniqueTitle } from "./helpers";

test("a deletion in flight shows its spinner on its own set and blocks every other set", async ({
  page,
  request,
}) => {
  await markConfigured(request);
  const seeded = await seedDuplicateSets(request, [
    uniqueTitle("In Flight"),
    uniqueTitle("Waiting"),
  ]);
  const pending = await getPendingSets(request);
  const [deleted, waiting] = seeded.map(({ keep }) => {
    const set = pending.find((s) => s.files.some((file) => file.file_path === keep));
    expect(set).toBeTruthy();
    return set!;
  });
  const deletedCard = page.getByTestId(`duplicate-set-${deleted.id}`);
  const waitingCard = page.getByTestId(`duplicate-set-${waiting.id}`);
  const waitingDelete = waitingCard.getByRole("button", { name: "Delete Duplicates" });
  const waitingExpand = waitingCard.getByRole("button", { name: waiting.title });
  const spinner = page.getByText("Processing deletion...");

  // The request waits here, so the deletion stays in flight until the page has been checked
  let release!: () => void;
  const released = new Promise<void>((resolve) => (release = resolve));
  await page.route("**/api/scan/duplicates/*/delete", async (route) => {
    await released;
    await route.continue();
  });

  await gotoApp(page, "/scan");
  // Expanded first, so its keep toggles are on screen during the deletion
  await waitingExpand.click();
  const keepToggles = waitingCard.getByRole("button", { name: /^(Keep|Delete)$/ });
  await expect(keepToggles).toHaveCount(2);

  await deletedCard.getByRole("button", { name: "Delete Duplicates" }).click();
  await deletedCard.getByRole("button", { name: "Test Deletion (Dry Run)" }).click();

  await expect(spinner).toHaveCount(1);
  await expect(deletedCard.getByText("Processing deletion...")).toBeVisible();
  // Every other set's controls wait for it
  await expect(waitingDelete).toBeDisabled();
  await expect(waitingExpand).toBeDisabled();
  for (const toggle of await keepToggles.all()) {
    await expect(toggle).toBeDisabled();
  }

  release();

  // Exact, as the toast's screen reader announcement repeats the title
  await expect(page.getByText("Dry Run Complete", { exact: true })).toBeVisible();
  await expect(spinner).toHaveCount(0);
  await expect(waitingDelete).toBeEnabled();
  await expect(waitingExpand).toBeEnabled();
});
