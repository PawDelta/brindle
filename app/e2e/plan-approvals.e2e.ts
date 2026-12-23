/* The approvals at the foot of a plan's left column, in real engines (jsdom has no layout): the longest
   status a row can carry and the summary under it stay inside the column, with none of the status or
   of the summary cut off. */

import { expect, test } from "@playwright/test";

test("a plan's approval status and summary fit the left column", async ({ page }) => {
  await page.goto("/shots/visuals.html?theme=dark&doc=spine&shared=1&role=required&picked=1");
  await page.getByTestId("plan-sign-off").click();
  const row = page.locator('[data-testid^="signoff-"][data-picked-after]');
  await expect(row).toHaveAttribute("data-state", "signed");
  const cut = await page.getByTestId("plan-left").evaluate((left) => {
    const edge = left.getBoundingClientRect().right;
    const parts = [...left.querySelectorAll<HTMLElement>('[data-testid^="signoff-"], [data-testid^="signoff-"] *, [data-testid="approvals-summary"], [data-testid="approvals-summary"] *')];
    return parts.filter((el) => el.getBoundingClientRect().right > edge || el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).display !== "inline")
      .map((el) => el.textContent);
  });
  expect(cut).toEqual([]);

  // Many reviewers in a short window: the rows scroll, and the summary stays on screen.
  await page.setViewportSize({ width: 1280, height: 550 });
  await row.evaluate((el) => { for (let n = 0; n < 14; n++) el.after(el.cloneNode(true)); });
  await expect(page.getByTestId("approvals-summary")).toBeInViewport({ ratio: 1 });
});
