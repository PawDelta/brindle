/* The Team chat journey in a real browser engine, over the fake daemon (shots/preview.html): card
   c2 writes it, z1 appends the cases of the cards built after c2 (docs/design/team-chat/spec.md,
   sections 3 and 7). The app's normal check runs only e2e/flows.e2e.ts, so this needs no marker.
   The scene (shots/teamChat.ts): Jon mentioned the person in #general; the Inbox lists it. */

import { expect, test } from "@playwright/test";

type Fake = { chatReads: { conv: string; seq: number }[] };

test("c2 a mention in a channel reaches the Inbox, opens the channel at the message and clears its mark", async ({ page }) => {
  await page.goto("/shots/preview.html?scene=chat&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");

  // The mention is a row of its own in the Inbox, and #general carries a mention mark with its count.
  const row = page.locator('[data-testid="chat-row"][data-kind="chat_mention"]');
  await expect(row).toHaveAttribute("data-state", "unread");
  const general = page.locator('button[data-conv="c_general"]');
  await expect(general).toHaveAttribute("data-mark", "mention");
  await expect(general.getByTestId("conv-count")).toHaveText("1");
  await expect(page.locator('button[data-conv="c_dev"]')).toHaveAttribute("data-mark", "none");

  // Open goes to the channel at that message.
  await row.getByTestId("row-go").click();
  const channel = page.getByRole("region", { name: "#general" });
  await expect(channel).toBeVisible();
  await expect(channel.locator('[data-testid="message-row"][data-seq="4"]')).toBeInViewport();
  await expect(general).toHaveAttribute("aria-current", "page");

  // Shown to its end, the channel is read: the daemon is told once, and the mark clears.
  await expect(general).toHaveAttribute("data-mark", "none");
  await expect(general.getByTestId("conv-count")).toHaveCount(0);
  const reads = await page.evaluate(() => (window as unknown as { fake: Fake }).fake.chatReads);
  expect(reads).toEqual([{ conv: "c_general", seq: 4 }]);
});
