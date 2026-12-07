import dgram from "node:dgram";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test } from "@playwright/test";

import { api, login, shot } from "./helpers";

const TLOG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../testdata/real/ardusub_bench.tlog");

/** The real ArduSub MAVLink frames, as a ground station forwards them (one frame per datagram). */
function frames(): Buffer[] {
  const b = fs.readFileSync(TLOG), out: Buffer[] = [];
  for (let i = 0; i + 10 < b.length;) {
    const n = b[i + 9], size = b[i + 8] === 0xfe ? 8 + n : 12 + n + (b[i + 10] & 1 ? 13 : 0);
    out.push(b.subarray(i + 8, i + 8 + size));
    i += 8 + size;
  }
  return out;
}

// A pilot opens Connect and clicks Connect on QGroundControl: REDline listens on a port at once and the card says
// "Waiting". They apply the one forwarding setting (here: the real ArduSub stream sent to that port) → the card says
// Connected (survives closing the drawer and reloading); when the app goes quiet it says so; Disconnect stops it.
test("connect: app card goes waiting → connected → no data → disconnected", async ({ page }) => {
  test.setTimeout(180_000);
  await page.setViewportSize({ width: 1500, height: 1000 });
  await login(page);
  const prior = await api<{ feeds: { run_id: string; app: string | null }[] }>(page, "/connect/discovered");
  for (const f of prior.feeds.filter((x) => x.app === "qgc")) await api(page, `/live/${f.run_id}/stop`, { method: "POST", data: {} });
  const prog = await api<{ id: string }>(page, "/programs", { method: "POST", data: { name: `E2E connect ${Date.now().toString(36)}` } });
  await page.goto("/#/");
  await page.getByRole("link", { name: "Connect a source" }).click();
  await expect(page.locator(".page-head h2")).toHaveText("Connect");
  await page.getByLabel("Record into program").selectOption(prog.id);
  // each app carries its real product logo (vendored, so it loads offline) and team sources sit on the same page
  const logos = page.locator(".cx-logos img");
  expect(await logos.count()).toBeGreaterThanOrEqual(8);
  for (const img of await logos.all()) expect(await img.evaluate((i: HTMLImageElement) => i.complete && i.naturalWidth > 0)).toBe(true);
  const team = page.locator(".cx-group", { hasText: "Team sources" });
  for (const n of ["Slack", "Microsoft Teams", "Jira", "GitLab"]) await expect(team.locator(".src-tile", { hasText: n })).toBeVisible();
  await shot(page, "connect-logos");
  const card = page.locator('.cx-app[data-app="qgc"]');
  await card.getByRole("button", { name: "Connect" }).click();
  const drawer = page.getByRole("dialog", { name: "Connect QGroundControl" });
  await expect(drawer).toContainText("Enable MAVLink forwarding");
  await expect(drawer.locator(".cx-status")).toContainText("Waiting for data on UDP");
  const port = Number(/Waiting for data on UDP \S+:(\d+)/.exec((await drawer.locator(".cx-status").textContent())!)![1]);
  await expect(card).toContainText(`Waiting for data on :${port}`); // listening already, before any data
  await shot(page, "connect-waiting");

  const sock = dgram.createSocket("udp4"), fr = frames();
  let i = 0;
  let timer: ReturnType<typeof setInterval> | undefined = setInterval(() => { for (let k = 0; k < 20; k++) sock.send(fr[i++ % fr.length], port, "127.0.0.1"); }, 100);
  try {
    await expect(drawer.locator(".cx-status")).toContainText("Connected and recording", { timeout: 30_000 });
    await shot(page, "connect-recording");
    await drawer.getByRole("button", { name: "Close" }).click();
    await expect(card).toContainText(`Connected · receiving on :${port}`);
    await page.reload();
    await expect(card).toContainText(`Connected · receiving on :${port}`, { timeout: 10_000 });
    await shot(page, "connect-card-connected");

    await card.getByRole("button", { name: "Details" }).click();
    await drawer.getByRole("button", { name: /Open live view/ }).click();
    await expect(page.locator(".ts-chart").first()).toBeVisible({ timeout: 30_000 });
    await shot(page, "connect-live");

    clearInterval(timer);
    timer = undefined; // the ground station stops sending
    await page.goto("/#/connect");
    await expect(card).toContainText("No data for", { timeout: 30_000 });
    await card.getByRole("button", { name: "Disconnect" }).click();
    await expect(card.getByRole("button", { name: "Connect" })).toBeVisible({ timeout: 10_000 });
  } finally {
    if (timer) clearInterval(timer);
    sock.close();
  }
});

// Instruments: a bench engineer clicks Connect on "Bench instruments (SCPI)" → a live feed exists and the drawer hands
// them the script for the PC wired to the instrument, already pointing at that feed.
test("connect: instrument tile gives a ready-to-run script for its own feed", async ({ page }) => {
  page.setDefaultTimeout(8000); expect.configure({ timeout: 8000 });
  await page.setViewportSize({ width: 1500, height: 1000 });
  await login(page);
  const prog = await api<{ id: string }>(page, "/programs", { method: "POST", data: { name: `E2E instruments ${Date.now().toString(36)}` } });
  await page.goto("/#/connect");
  await page.getByLabel("Record into program").selectOption(prog.id);
  const group = page.locator(".cx-group", { hasText: "Instruments" });
  for (const id of ["nidaq", "scpi", "labjack"]) await expect(group.locator(`.cx-app[data-app="${id}"] .cx-logos img`).first()).toBeVisible();
  await group.locator('.cx-app[data-app="scpi"]').getByRole("button", { name: "Connect" }).click();
  const drawer = page.getByRole("dialog", { name: "Connect Bench instruments (SCPI)" });
  await drawer.getByRole("button", { name: "Create live channel" }).click();
  const code = drawer.locator(".cx-code");
  await expect(code).toContainText("from redline.instruments import poll, scpi");
  const live = await api<{ feeds: { id: string; name: string; program_id?: string }[] }>(page, "/live");
  const feed = live.feeds.find((f) => f.name === "Bench instruments (SCPI)");
  expect(feed).toBeTruthy();
  await expect(code).toContainText(`rl.live_stream("${feed!.id}"`);
  await shot(page, "connect-instrument-script");
  await api(page, `/live/${feed!.id}/stop`, { method: "POST", data: {} });
});
