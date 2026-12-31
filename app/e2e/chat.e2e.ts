/* The Team chat journey in a real browser engine, over the fake daemon (shots/preview.html): card
   c2 writes it, z1 appends the cases of the cards built after c2 (docs/design/team-chat/spec.md,
   sections 3 and 7). The app's normal check runs only e2e/flows.e2e.ts, so this needs no marker.
   The scene (shots/teamChat.ts): Jon mentioned the person in #general; Chat opens it. */

import { expect, test } from "@playwright/test";

type Fake = {
  chatReads: { conv: string; seq: number }[];
};

test("c2 a channel mention stays out of the Inbox, counts on Chat, opens the channel at the message and clears its mark", async ({ page }) => {
  await page.goto("/shots/preview.html?scene=chat&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");

  // Mentions are reached in Chat: its place counts this one, and so does #general in its list.
  await expect(page.locator('[data-testid="chat-row"][data-kind="chat_mention"]')).toHaveCount(0);
  const badge = page.getByTestId("chat-badge");
  await expect(badge).toHaveText("1");
  await page.locator('[data-place="chat"]').click();
  const general = page.locator('button[data-conv="c_general"]');
  await expect(general).toHaveAttribute("data-mark", "mention");
  await expect(general.getByTestId("conv-count")).toHaveText("1");
  await expect(page.locator('button[data-conv="c_dev"]')).toHaveAttribute("data-mark", "none");

  // The channel opens at the mentioned message.
  await general.click();
  const channel = page.getByRole("region", { name: "#general" });
  await expect(channel).toBeVisible();
  await expect(channel.locator('[data-testid="message-row"][data-seq="4"]')).toBeInViewport();
  await expect(general).toHaveAttribute("aria-current", "page");

  // Shown to its end, the channel is read: the daemon is told once, and the mark clears.
  await expect(general).toHaveAttribute("data-mark", "none");
  await expect(general.getByTestId("conv-count")).toHaveCount(0);
  await expect(badge).toHaveCount(0);
  const reads = await page.evaluate(() => (window as unknown as { fake: Fake }).fake.chatReads);
  expect(reads).toEqual([{ conv: "c_general", seq: 4 }]);
});

test("the list stays at the newest message while the message box grows", async ({ page }) => {
  await page.goto("/shots/preview.html?scene=chat&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  await page.evaluate(() => {
    const { chat } = (window as unknown as { fake: { data: { chat: { messages: Record<string, { seq: number }[]>; state: { conversations: { conv: string }[] } } } } }).fake.data;
    const [first] = chat.messages.c_general;
    chat.messages.c_dev = Array.from({ length: 40 }, (_, i) => ({ ...first, id: `x${i}`, seq: i + 1 }));
    Object.assign(chat.state.conversations.find((c) => c.conv === "c_dev")!, { head: 40, read_seq: 40 });
  });
  await page.locator('[data-place="chat"]').click();
  await page.locator('button[data-conv="c_dev"]').click();
  const channel = page.getByRole("region", { name: "#dev" });
  const left = () => channel.getByTestId("message-list").evaluate((el) => Math.round(el.scrollHeight - el.scrollTop - el.clientHeight));
  await expect.poll(left).toBe(0);
  const box = channel.getByRole("textbox").first();
  await box.click();
  for (const line of ["one", "two", "three"]) {
    await box.pressSequentially(line);
    await box.press("Shift+Enter");
  }
  await expect.poll(left).toBe(0);
});

// z1 appends the cases of the cards built after c2 that have a screen in this scene. l2's Library card, r2's
// board order and team rules, and a3's work requests are drawn by their own component tests (e2e-report.md).

test("b2 a channel linked to Slack carries the mark and its pop-up, and a message from Slack is tagged via Slack", async ({ page }) => {
  await page.goto("/shots/preview.html?scene=chat&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  await page.locator('[data-place="chat"]').click();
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
  await expect(fromSlack).toContainText("Maya");
  await expect(channel.locator('[data-testid="message-row"][data-seq="1"]').getByTestId("via-slack")).toHaveCount(0);

  // A channel that is not linked has no mark.
  await page.locator('button[data-conv="c_dev"]').click();
  await expect(page.getByRole("region", { name: "#dev" }).getByTestId("slack-mark")).toHaveCount(0);
});

test("r2 with Team chat switched off for the organization, the Channels and Direct messages groups are gone", async ({ page }) => {
  // On, the same organization's sidebar has its groups.
  await page.goto("/shots/preview.html?scene=chat&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  await page.locator('[data-place="chat"]').click();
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
