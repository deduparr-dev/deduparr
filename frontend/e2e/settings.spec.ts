import { test, expect, type APIRequestContext } from "@playwright/test";
import {
  deleteConfig,
  getConfig,
  gotoApp,
  markConfigured,
  markJellyfinConfigured,
  markJellyfinUnconfigured,
  markServicesConfigured,
  markServicesUnconfigured,
  markUnconfigured,
  setConfig,
} from "./helpers";

test.describe("settings", () => {
  test.beforeEach(async ({ request }) => {
    await markConfigured(request);
    await setConfig(request, "enable_deep_scan", "false");
    await setConfig(request, "prefer_arr_quality_profile", "false");
    await setConfig(request, "radarr_path_mappings", "");
    await deleteConfig(request, "arr_follow_kept_copy");
  });

  // The deletion specs rely on following the kept copy, which is on while unset
  test.afterEach(async ({ request }) => {
    await deleteConfig(request, "arr_follow_kept_copy");
  });

  test("renders the configuration sections", async ({ page }) => {
    await gotoApp(page, "/settings");

    await expect(page.getByText("General Settings").first()).toBeVisible();
    await expect(page.getByText("Scan Settings").first()).toBeVisible();
    await expect(page.getByText("Email Notifications").first()).toBeVisible();
  });

  test("deep scan reflects the value stored in the backend", async ({ page, request }) => {
    await setConfig(request, "enable_deep_scan", "true");
    await gotoApp(page, "/settings");

    await expect(page.locator("#enable-deep-scan")).toBeChecked();
  });

  test("toggling deep scan and saving persists to the backend", async ({ page, request }) => {
    await gotoApp(page, "/settings");

    const deepScan = page.locator("#enable-deep-scan");
    await expect(deepScan).not.toBeChecked();

    await deepScan.check();
    await page.getByRole("button", { name: "Save Configuration" }).click();

    // The value really reached the database, not just React state.
    await expect
      .poll(async () => (await getConfig(request)).enable_deep_scan, { timeout: 10_000 })
      .toBe("true");
  });

  test("toggling *arr quality profile and saving persists to the backend", async ({
    page,
    request,
  }) => {
    await gotoApp(page, "/settings");

    const preferArr = page.locator("#prefer-arr-quality-profile");
    await expect(preferArr).not.toBeChecked();

    await preferArr.check();
    await page.getByRole("button", { name: "Save Configuration" }).click();

    await expect
      .poll(async () => (await getConfig(request)).prefer_arr_quality_profile, {
        timeout: 10_000,
      })
      .toBe("true");
  });

  test("following the kept copy is on until switched off, and switching it off persists", async ({
    page,
    request,
  }) => {
    await gotoApp(page, "/settings");

    const follow = page.locator("#arr-follow-kept-copy");
    await expect(follow).toBeChecked();

    await follow.uncheck();
    await page.getByRole("button", { name: "Save Configuration" }).click();

    await expect
      .poll(async () => (await getConfig(request)).arr_follow_kept_copy, { timeout: 10_000 })
      .toBe("false");
  });

  test("Radarr path mappings are saved, and can be cleared", async ({ page, request }) => {
    await gotoApp(page, "/settings");
    await page.getByRole("button", { name: "Radarr" }).click();

    const mappings = page.locator("#path-mappings");
    await mappings.fill("/data/movies=/movies");
    await page.getByRole("button", { name: "Save Configuration" }).click();

    await expect
      .poll(async () => (await getConfig(request)).radarr_path_mappings, { timeout: 10_000 })
      .toBe("/data/movies=/movies");

    await gotoApp(page, "/settings");
    await page.getByRole("button", { name: "Radarr" }).click();
    await expect(page.locator("#path-mappings")).toHaveValue("/data/movies=/movies");

    await page.locator("#path-mappings").fill("");
    await page.getByRole("button", { name: "Save Configuration" }).click();
    await expect
      .poll(async () => (await getConfig(request)).radarr_path_mappings, { timeout: 10_000 })
      .toBe("");
  });

  test("a saved setting survives a full page reload", async ({ page }) => {
    await gotoApp(page, "/settings");

    await page.locator("#enable-deep-scan").check();
    await page.getByRole("button", { name: "Save Configuration" }).click();

    await expect(page.locator("#enable-deep-scan")).toBeChecked();

    await gotoApp(page, "/settings");
    await expect(page.locator("#enable-deep-scan")).toBeChecked();
  });

  test("email notification fields appear only when enabled", async ({ page }) => {
    await gotoApp(page, "/settings");

    const toggle = page.locator("#enable-email-notifications");
    await expect(page.locator("#notification-email")).toBeHidden();

    await toggle.check();
    await expect(page.locator("#notification-email")).toBeVisible();
    await expect(page.locator("#smtp-host")).toBeVisible();
  });
});

test.describe("settings connection tests", () => {
  test.beforeEach(async ({ request }) => {
    await markConfigured(request);
    await markJellyfinConfigured(request);
    await markServicesConfigured(request);
  });

  test.afterEach(async ({ request }) => {
    await markServicesUnconfigured(request);
    await markJellyfinUnconfigured(request);
  });

  // The page never gets a saved key or password, only that one is saved: its
  // field stays blank, a save keeps it, and a test runs with it
  for (const tab of ["Jellyfin", "Radarr", "Sonarr", "qBittorrent"]) {
    test(`${tab} keeps and tests with what is saved`, async ({ page }) => {
      const openTab = () => page.getByRole("button", { name: tab, exact: true }).click();
      const secret = page.locator(tab === "qBittorrent" ? "#password" : "#api-key");
      await gotoApp(page, "/settings");
      await openTab();
      await expect(secret).toHaveValue("");
      await expect(secret).toHaveAttribute("placeholder", /^Saved/);

      await page.getByRole("button", { name: "Save Configuration" }).click();
      await expect(page.getByText("Configuration saved").first()).toBeVisible();

      await gotoApp(page, "/settings");
      await openTab();
      await expect(secret).toHaveAttribute("placeholder", /^Saved/);
      await page.getByRole("button", { name: "Test Connection" }).click();
      await expect(page.getByText("Connection successful")).toBeVisible();
    });
  }

  test("a failed test says why", async ({ page }) => {
    await gotoApp(page, "/settings");
    await page.getByRole("button", { name: "Radarr", exact: true }).click();
    await page.locator("#api-key").fill("not-the-key");
    await page.getByRole("button", { name: "Test Connection" }).click();

    await expect(page.getByText("Connection failed")).toBeVisible();
    await expect(page.getByText("API key invalid or unauthorized")).toBeVisible();
  });
});

test.describe("the quality profile for titles an *arr does not track", () => {
  test.beforeEach(async ({ request }) => {
    await markConfigured(request);
    await markServicesConfigured(request);
    await setConfig(request, "prefer_arr_quality_profile", "true");
  });

  test.afterEach(async ({ request }) => {
    await markServicesUnconfigured(request);
    await setConfig(request, "prefer_arr_quality_profile", "false");
    await deleteConfig(request, "radarr_reference_quality_profile");
  });

  test("is saved, and can be cleared", async ({ page, request }) => {
    const savedProfile = async () => (await getConfig(request)).radarr_reference_quality_profile;
    const save = page.getByRole("button", { name: "Save Configuration" });
    const profile = page.getByLabel("Quality profile for movies Radarr does not track");
    const choices = ["None, use Deduparr's score", "Any"];
    await gotoApp(page, "/settings");

    await expect(profile.getByRole("option")).toHaveText(choices);
    await expect(profile).toHaveValue("");
    await expect(page.getByText(/^There is no profile/)).toHaveCount(0);
    await profile.selectOption("Any");
    await save.click();
    await expect.poll(savedProfile, { timeout: 10_000 }).toBe("Any");
    await expect(profile.getByRole("option")).toHaveText(choices);

    // Still there, and still to be cleared, while Radarr does not answer
    await setConfig(request, "radarr_url", "http://127.0.0.1:9");
    await gotoApp(page, "/settings");
    await expect(page.getByText(/^Failed to connect to/)).toBeVisible();
    await expect(profile).toHaveValue("Any");
    await profile.selectOption("");
    await save.click();
    await expect.poll(savedProfile, { timeout: 10_000 }).toBe("");
  });

  test("is said to be gone when Radarr no longer has it", async ({ page, request }) => {
    await setConfig(request, "radarr_reference_quality_profile", "Renamed");
    await gotoApp(page, "/settings");

    await expect(page.getByText('There is no profile "Renamed" any more')).toBeVisible();
  });

  test("can be chosen for a saved *arr, while profiles are preferred", async ({
    page,
    request,
  }) => {
    const preferArr = page.locator("#prefer-arr-quality-profile");
    const profiles = page.getByLabel(/^Quality profile for/);
    await gotoApp(page, "/settings");
    await expect(profiles).toHaveCount(2);
    await preferArr.uncheck();
    await expect(profiles).toHaveCount(0);

    await deleteConfig(request, "radarr_url");
    await deleteConfig(request, "sonarr_api_key");
    await gotoApp(page, "/settings");
    await expect(preferArr).toBeChecked();
    await expect(profiles).toHaveCount(0);
  });
});

/** What each tab's address is stored with */
const CONNECTIONS = {
  Jellyfin: ["jellyfin_url", "jellyfin_api_key"],
  Radarr: ["radarr_url", "radarr_api_key"],
  Sonarr: ["sonarr_url", "sonarr_api_key"],
  qBittorrent: ["qbittorrent_url", "qbittorrent_username", "qbittorrent_password"],
  General: ["smtp_host", "smtp_user", "smtp_password"],
};

test.describe("settings disconnecting", () => {
  async function disconnectAll(request: APIRequestContext) {
    await markUnconfigured(request);
    const keys = ["email_notifications_enabled", "smtp_port", ...Object.values(CONNECTIONS).flat()];
    for (const key of keys) await deleteConfig(request, key);
  }

  test.beforeEach(async ({ request }) => {
    await disconnectAll(request);
    await setConfig(request, "email_notifications_enabled", "true");
  });

  test.afterEach(async ({ request }) => {
    await disconnectAll(request);
  });

  for (const tabs of [
    ["Jellyfin", "Radarr"],
    ["Sonarr", "qBittorrent", "General"],
  ]) {
    test(`emptying the address of ${tabs.join(", ")} disconnects nothing else`, async ({
      page,
      request,
    }) => {
      const gone: string[] = [];
      const kept = ["plex_auth_token", "plex_server_name", "plex_server_url"];
      for (const [tab, keys] of Object.entries(CONNECTIONS)) {
        (tabs.includes(tab) ? gone : kept).push(...keys);
      }
      for (const key of gone) await setConfig(request, key, "saved");
      await gotoApp(page, "/settings");
      // Connected since the form was opened, which still shows them as empty
      for (const key of kept) await setConfig(request, key, "saved");

      for (const tab of tabs) {
        await page.getByRole("button", { name: tab, exact: true }).click();
        await page.locator(tab === "General" ? "#smtp-host" : "#url").fill("");
        if (tab === "General") await page.locator("#enable-email-notifications").uncheck();
      }
      await page.getByRole("button", { name: "Save Configuration" }).click();

      const stored = async () => Object.keys(await getConfig(request));
      await expect
        .poll(async () => (await stored()).filter((key) => gone.includes(key)))
        .toEqual([]);
      expect(await stored()).toEqual(expect.arrayContaining(kept));
    });
  }

  test("connecting a service, and emptying the SMTP port, disconnects nothing", async ({
    page,
    request,
  }) => {
    for (const key of CONNECTIONS.General) await setConfig(request, key, "saved");
    await setConfig(request, "smtp_port", "25");
    await gotoApp(page, "/settings");

    await page.locator("#smtp-port").fill("");
    await page.getByRole("button", { name: "Radarr", exact: true }).click();
    // As pasted, with spaces that the field does not show
    await page.locator("#url").fill(" http://radarr.test ");
    await page.locator("#api-key").fill("typed");
    await page.getByRole("button", { name: "Save Configuration" }).click();

    // The form shows 587 for a port that is not set
    await expect.poll(async () => (await getConfig(request)).smtp_port).toBe("587");
    const stored = await getConfig(request);
    expect(stored).toMatchObject({ radarr_url: "http://radarr.test", smtp_host: "saved" });
    expect(Object.keys(stored)).toEqual(
      expect.arrayContaining([...CONNECTIONS.Radarr, ...CONNECTIONS.General])
    );
  });
});
