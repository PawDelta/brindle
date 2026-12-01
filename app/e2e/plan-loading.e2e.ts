import { expect, test } from "@playwright/test";

test("a narrow planning doc keeps its header, viewport and footer in place when it loads", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 720 });
  await page.route("**/plan-loading-check", (route) => route.fulfill({
    contentType: "text/html",
    body: '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><div id="root"></div><script type="module" src="/e2e/plan-loading-fixture.tsx"></script>',
  }));
  await page.goto("/plan-loading-check");
  await expect(page.locator("[data-layout=planning-doc][data-folded=true]")).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  const geometry = async () => ({
    header: await page.locator("header").boundingBox(),
    viewport: await page.locator("[data-layout=planning-doc] article").first().locator("..").boundingBox(),
    footer: await page.locator("footer").boundingBox(),
  });
  const pending = await geometry();

  await page.evaluate(() => (window as unknown as { showPlan(): void }).showPlan());
  await expect(page.getByTestId("plan-next-decision")).toBeVisible();
  await expect(page.getByTestId("plan-toolbar-trailing").locator("[data-queue-count]")).toBeVisible();
  await expect(page.getByTestId("rail-queue")).toBeVisible();
  await expect(page.locator("[data-layout=planning-doc][data-folded=true]")).toBeVisible();

  const loaded = await geometry();
  expect(loaded).toEqual(pending);
});
