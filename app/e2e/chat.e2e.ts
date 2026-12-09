/* The Team chat journey in a real browser engine, over the fake daemon (shots/preview.html): card
   c2 writes it, z1 appends the cases of the cards built after c2 (docs/design/team-chat/spec.md,
   sections 3 and 7). The app's normal check runs only e2e/flows.e2e.ts, so this needs no marker. */

import { expect, test } from "@playwright/test";
import { NotBuilt } from "../src/chatStub";

test("c2 a mention in a channel reaches the Inbox, opens the channel at the message and clears its mark", async ({ page }) => {
  await page.goto("/shots/preview.html?scene=chat&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  await expect(page.getByRole("region", { name: "Chat" })).toBeVisible();
  throw new NotBuilt("c2", "app/e2e/chat.e2e.ts");
});
