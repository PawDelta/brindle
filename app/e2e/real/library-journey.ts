import { expect, type Browser, type BrowserContext, type Page } from "@playwright/test";

export type Who = "owner" | "member";

const appUrl = (who: Who) => `http://127.0.0.1:${process.env[`E2E_${who.toUpperCase()}_PORT`]}`;

export async function drive<T>(action: string, body: Record<string, unknown>): Promise<T> {
  const got = await fetch(`${process.env.E2E_DRIVER}/${action}`, { method: "POST", body: JSON.stringify(body) });
  const answer = await got.json();
  if (!got.ok) throw new Error(`the driver's ${action}: ${answer.error ?? got.status}`);
  return answer as T;
}

export async function open(browser: Browser, who: Who): Promise<{ context: BrowserContext; page: Page }> {
  const base = appUrl(who);
  const context = await browser.newContext({ baseURL: base,
    storageState: { cookies: [], origins: [{ origin: base, localStorage: [{ name: "brindle.demo.offered", value: "1" }] }] } });
  const page = await context.newPage();
  await page.goto("/");
  const skip = page.getByRole("button", { name: "Skip for now" });
  const inbox = page.getByRole("complementary", { name: "Sidebar" }).getByRole("button", { name: "Inbox" });
  await expect(inbox.or(skip).first()).toBeVisible();
  if (await skip.isVisible()) await skip.click();
  const walkthrough = page.getByRole("dialog", { name: "Walkthrough" });
  await expect(walkthrough).toBeVisible();
  await walkthrough.getByRole("button", { name: "Skip" }).click();
  await inbox.click();
  await page.locator('[data-place="chat"]').click();
  await expect(page.getByTestId("chat-groups")).toBeVisible();
  return { context, page };
}
