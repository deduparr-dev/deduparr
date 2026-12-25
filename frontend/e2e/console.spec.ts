import { test, expect } from "@playwright/test";
import { gotoApp } from "./helpers";

// A production build filters secrets out of its console. Every error showed as {} there
test("an error in the console says what went wrong, without its secrets", async ({ page }) => {
  await gotoApp(page, "/");
  const lines: string[] = [];
  page.on("console", (message) => lines.push(message.text()));

  await page.evaluate(() => {
    console.error("Failed:", new TypeError("nothing answered"));
    console.error("Failed:", new Error("GET http://plex.test/?token=abc"));
  });

  expect(lines).toEqual([
    "Failed: TypeError: nothing answered",
    "Failed: error: GET http://plex.test/?token=***REDACTED***",
  ]);
});
