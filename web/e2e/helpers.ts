import { expect, Page } from "@playwright/test";

export const USER = process.env.E2E_USER ?? "lead";
export const PASS = process.env.E2E_PASS ?? "demo-lead";
export const SHOTS = process.env.E2E_SHOTS ?? "e2e-shots";

export async function login(page: Page, user = USER, pass = PASS, sector: string | null = "all") {
  await page.goto("/");
  await page.getByRole("button", { name: "Sign in with SSO" }).click();
  await page.locator("#username").fill(user);
  await page.locator("#password").fill(pass);
  await page.locator("#kc-login").click();
  await expect(page.locator("nav").getByRole("link", { name: "Programs" })).toBeVisible();
  if (sector) { // first sign-in asks for a sector; specs that are not about it see every app
    await page.evaluate((s) => { localStorage.setItem("redline.sector", s); window.dispatchEvent(new Event("redline:sector")); }, sector);
  }
}

/** Layout must never scroll sideways (the bug from the user's screenshot). */
export async function expectNoHorizontalScroll(page: Page) {
  const overflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    return {
      doc: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      main: main ? main.scrollWidth - main.clientWidth : 0,
    };
  });
  expect(overflow.doc, "page scrolls horizontally").toBeLessThanOrEqual(1);
  expect(overflow.main, "main content scrolls horizontally").toBeLessThanOrEqual(1);
}

export async function shot(page: Page, name: string) {
  await page.waitForTimeout(400);
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: false });
}

export async function api<T>(page: Page, path: string, init: { method?: string; data?: unknown } = {}): Promise<T> {
  const token = await page.evaluate(() => {
    const k = Object.keys(sessionStorage).find((x) => x.startsWith("oidc.user:"));
    return k ? JSON.parse(sessionStorage.getItem(k)!).access_token : "";
  });
  const res = await page.request.fetch(`/api${path}`, {
    method: init.method ?? "GET", data: init.data, headers: { authorization: `Bearer ${token}` },
  });
  expect(res.ok(), `${init.method ?? "GET"} ${path} → ${res.status()}`).toBeTruthy();
  return res.status() === 204 ? (undefined as T) : res.json();
}
