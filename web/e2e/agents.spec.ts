import { expect, test } from "@playwright/test";

import { api, expectNoHorizontalScroll, login, shot } from "./helpers";

type Run = { id: string; name: string; status: string };

// Needs a program with a ready run that failed a limit check, and the org's AI model online (Settings → AI).
test("agent from a preset reviews a real run; report shows evidence chart; run page lists it", async ({ page }) => {
  test.setTimeout(300_000);
  await login(page);
  const st = await api<{ online: boolean }>(page, "/analyst/status");
  test.skip(!st.online, "AI model offline");
  let target: { pid: string; run: Run } | undefined;
  for (const p of await api<{ id: string; my_role: string | null }[]>(page, "/programs")) {
    for (const r of (await api<Run[]>(page, `/programs/${p.id}/runs`)).filter((x) => x.status === "ready").slice(0, 20)) {
      const checks = await api<{ passed: boolean | null }[]>(page, `/runs/${r.id}/checks`);
      if (checks.some((c) => c.passed === false)) { target = { pid: p.id, run: r }; break; }
    }
    if (target) break;
  }
  test.skip(!target, "no run with a failed check");
  const { pid, run } = target!;

  await page.goto(`/#/programs/${pid}/agents`);
  await page.getByRole("button", { name: "+ Investigator" }).click();
  await page.getByLabel("Agent name").fill(`e2e Investigator ${Date.now()}`);
  await page.getByRole("button", { name: "Turn on" }).click();
  await page.getByLabel("Run to review").selectOption(run.id);
  await page.getByRole("button", { name: "Run now" }).click();
  const report = page.locator(".agent-report").first();
  await expect(report.locator(".pill", { hasText: /done|failed/ })).toBeVisible({ timeout: 240_000 });
  await expect(report.locator(".pill", { hasText: "done" })).toBeVisible();
  await expect(report.locator(".turn-text")).not.toBeEmpty();
  await expect(report.getByText(/worked [\d.]+ s · \d+ sources/)).toBeVisible();
  await expect(report.locator(".evidence canvas").first()).toBeVisible({ timeout: 20_000 });
  await expectNoHorizontalScroll(page);
  await shot(page, "agent-report");

  await page.goto(`/#/runs/${run.id}`);
  await expect(page.getByRole("heading", { name: "Agent reports" })).toBeVisible({ timeout: 20_000 });
  await shot(page, "run-agent-reports");

  await page.goto(`/#/programs/${pid}/agents`);
  page.once("dialog", (d) => d.accept());
  await page.locator(".section-head").getByRole("button", { name: "Delete" }).click();
});

test("agents tab: presets, create, toggle off, delete (no model call)", async ({ page }) => {
  await login(page);
  const p = (await api<{ id: string; my_role: string | null }[]>(page, "/programs"))[0];
  test.skip(!p, "no program");
  for (const a of await api<{ id: string; name: string }[]>(page, `/programs/${p.id}/agents`)) {
    if (a.name.startsWith("e2e ")) await api(page, `/agents/${a.id}`, { method: "DELETE" });  // leftovers of a failed run
  }
  await page.goto(`/#/programs/${p.id}/agents`);
  for (const n of ["+ Investigator", "+ Morning brief", "+ Static fire reviewer"]) await expect(page.getByRole("button", { name: n })).toBeVisible();
  await page.getByRole("button", { name: "+ Morning brief" }).click();
  await page.getByLabel("Agent name").fill(`e2e brief ${Date.now()}`);
  await page.getByRole("button", { name: "Turn on" }).click();
  const row = page.locator("tr.selected");
  await expect(row.getByText(/Daily at 6:00 UTC/)).toBeVisible();
  await row.getByRole("checkbox").click();
  await expect(row.getByRole("checkbox")).not.toBeChecked();
  await expectNoHorizontalScroll(page);
  await shot(page, "agents-tab");
  page.once("dialog", (d) => d.accept());
  await page.locator(".section-head").getByRole("button", { name: "Delete" }).click();
  await expect(row).toHaveCount(0);
});
