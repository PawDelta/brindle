/* The Team chat journey in a real browser engine, over the fake daemon (shots/preview.html): card
   c2 writes it, z1 appends the cases of the cards built after c2 (docs/design/team-chat/spec.md,
   sections 3 and 7). The app's normal check runs only e2e/flows.e2e.ts, so this needs no marker.
   The scene (shots/teamChat.ts): Jon mentioned the person in #general; the Inbox lists it. */

import { expect, test } from "@playwright/test";

type Fake = {
  chatReads: { conv: string; seq: number }[];
  chatSent: { conv: string; text: string; mentions: { handle: string; sub: string; session?: string }[] }[];
};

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

test("s3 Active work: Tell a teammate's session, check its status, and read its transcript with no answer buttons", async ({ page }) => {
  await page.goto("/shots/preview.html?scene=chat&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  await page.locator('button[data-conv="c_general"]').click();
  const channel = page.getByRole("region", { name: "#general" });
  await expect(channel).toBeVisible();

  // Active work, from the header: Maya's session, by repository, waiting on her (UC-16, UC-24, UC-86).
  await channel.getByTestId("active-work-toggle").click();
  const row = page.getByTestId("work-row");
  await expect(row).toHaveAttribute("data-session", "s_cache");
  await expect(row).toHaveAttribute("data-state", "waiting_owner");
  await expect(row.locator('[data-field="repo"]')).toHaveText("github.com/acme/search");

  // Tell: a message in #general that mentions the session (UC-19).
  await row.getByTestId("work-tell").click();
  const tell = page.getByTestId("tell-sheet");
  await tell.getByRole("textbox").fill("The index moved to v2.");
  await tell.getByTestId("tell-send").click();
  await expect(tell).toHaveCount(0);
  const sent = await page.evaluate(() => (window as unknown as { fake: Fake }).fake.chatSent);
  expect(sent).toEqual([expect.objectContaining({ conv: "c_general",
    mentions: [expect.objectContaining({ handle: "maya.cache", sub: "u_maya", session: "s_cache" })] })]);

  // Check status answers from records: the milestone and the last turn, and sends nothing (UC-18).
  await row.getByTestId("work-status").click();
  const status = page.getByTestId("status-sheet");
  await expect(status.locator('[data-field="milestone"]')).toHaveText("cache warmed");
  await expect(status.getByTestId("status-last")).toHaveAttribute("data-state", "loaded");
  expect(await page.evaluate(() => (window as unknown as { fake: Fake }).fake.chatSent.length)).toBe(1);

  // Its transcript is the drawn view, read-only: the owner's request shows with no answer buttons (UC-25, UC-32).
  await status.getByRole("button", { name: "Open transcript" }).click();
  const transcript = page.getByTestId("read-only-surface");
  await expect(transcript).toHaveAttribute("data-state", "loaded");
  const ask = transcript.getByTestId("permission");
  await expect(ask).toHaveAttribute("data-state", "waiting-owner");
  await expect(ask.getByRole("button")).toHaveCount(0);
});

// z1 appends the cases of the cards built after c2 that have a screen in this scene. l2's Library card, r2's
// board order and team rules, and a3's work requests are drawn by their own component tests (e2e-report.md).

test("b2 a channel linked to Slack carries the mark and its pop-up, and a message from Slack is tagged via Slack", async ({ page }) => {
  await page.goto("/shots/preview.html?scene=chat&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  await expect(page.locator('button[data-conv="c_dev"]')).toBeVisible();
  await page.locator('button[data-conv="c_eng"]').click();
  const channel = page.getByRole("region", { name: "#eng" });
  await expect(channel).toBeVisible();

  // The linked mark in the header opens the Slack pop-up (UC-63).
  await channel.getByTestId("slack-mark").click();
  await expect(page.getByTestId("slack-pop")).toBeVisible();

  // Maya's message written in Slack shows under her name, tagged; Jon's, written here, is not (UC-63).
  const fromSlack = channel.locator('[data-testid="message-row"][data-seq="2"]');
  await expect(fromSlack.getByTestId("via-slack")).toBeVisible();
  await expect(fromSlack).toContainText("@maya");
  await expect(channel.locator('[data-testid="message-row"][data-seq="1"]').getByTestId("via-slack")).toHaveCount(0);

  // A channel that is not linked has no mark.
  await page.locator('button[data-conv="c_dev"]').click();
  await expect(page.getByRole("region", { name: "#dev" }).getByTestId("slack-mark")).toHaveCount(0);
});

test("r2 with Team chat switched off for the organization, the Channels and Direct messages groups are gone", async ({ page }) => {
  // On, the same organization's sidebar has its groups.
  await page.goto("/shots/preview.html?scene=chat&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  await expect(page.getByTestId("chat-groups")).toBeVisible();

  // UC-92: off, the sidebar has no chat groups and no conversation of the organization's.
  await page.goto("/shots/preview.html?scene=chat-off&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  await expect(page.getByTestId("chat-groups")).toHaveCount(0);
  await expect(page.locator("button[data-conv]")).toHaveCount(0);

  // The daemon's chat routes refuse while it is off.
  const status = await page.evaluate(async () => {
    const fake = (window as unknown as { fake: { client(): { chatMessages(conv: string): Promise<unknown> } } }).fake;
    try {
      await fake.client().chatMessages("c_general");
      return "answered";
    } catch (e) {
      return String((e as { code?: string }).code ?? e);
    }
  });
  expect(status).toBe("chat_off");
});
