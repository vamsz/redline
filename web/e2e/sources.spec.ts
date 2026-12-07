import { expect, test } from "@playwright/test";

import { api, expectNoHorizontalScroll, login, shot } from "./helpers";

// Needs a program connected to the real Mattermost by deploy/integrations/mattermost_source.py.
test("sources portal + ⌘K finds real chat next to runs", async ({ page }) => {
  await login(page);
  const progs = await api<{ id: string; name: string }[]>(page, "/programs");
  const p = progs.filter((x) => x.name.startsWith("INT-mattermost-")).sort((a, b) => b.name.localeCompare(a.name))[0];
  test.skip(!p, "run deploy/integrations/mattermost_source.py first");

  await page.goto(`/#/programs/${p.id}/connections`);
  const grid = page.locator(".src-grid");
  for (const n of ["Mattermost", "GitLab", "Jira", "Confluence", "SharePoint", "Microsoft Teams", "Slack"]) {
    await expect(grid.getByText(n, { exact: true })).toBeVisible();
  }
  await expect(grid.locator(".src-tile", { hasText: "Mattermost" }).getByText("1 connected")).toBeVisible();
  await expect(page.locator("tr", { hasText: "Range chat" }).getByText("ok")).toBeVisible();
  await expectNoHorizontalScroll(page);
  await shot(page, "sources-portal");

  await page.keyboard.press("Control+k");
  await page.locator(".palette input").fill("sample_imu");
  const chat = page.locator(".palette-item", { hasText: "Flight Test" }).first();
  await expect(chat).toBeVisible();
  await expect(chat.locator("img.palette-logo")).toBeVisible();
  await expect(page.locator(".palette-item", { hasText: "Run" }).first()).toBeVisible();
  await shot(page, "sources-search");
});
