import { expect, type Page } from "@playwright/test";

/* The Settings or Library rail's Back, which names the page it goes to. */
export const railBack = (p: Page) =>
  p.getByRole("complementary", { name: "Sidebar" }).getByRole("button", { name: /^← / });

/* Press it, and check the page it names is the one on screen. */
export async function leaveRail(p: Page) {
  const back = railBack(p);
  const place = (await back.innerText()).replace("←", "").trim();
  await back.click();
  await expect(back).toHaveCount(0);
  if (place.startsWith("# ")) await expect(p.getByTestId("channel-header")).toContainText(place.slice(2));
  if (place === "Inbox") await expect(p.getByRole("main").getByRole("region", { name: "Inbox" })).toBeVisible();
}
