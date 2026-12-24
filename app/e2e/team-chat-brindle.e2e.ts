/* The @brindle journey in a real browser engine, over the fake daemon (shots/preview.html, scene in
   shots/teamBrindle.ts): David asks, @brindle answers; Sam gets the work request David passed through it.
   What the server does (answering, adding a notice) the test delivers as the daemon's chat link would. */

import { expect, test, type Page } from "@playwright/test";

type Fake = {
  chatSent: { conv: string; text: string; mentions: { handle: string; sub: string }[] }[];
  chatArrive(conv: string, message: Record<string, unknown>): void;
  data: { chat: {
    pending: { client_id: string }[];
    members: Record<string, { sub: string }[]>;
    requests: { state: string; exchange: { by: { sub: string }; type: string }[] }[];
  } };
};

const PLAN = "adoc_0123456789abcdef01234567";

async function general(page: Page, scene = "team-brindle") {
  await page.goto(`/shots/preview.html?scene=${scene}&theme=light&renderer=dom`);
  await page.waitForSelector("html[data-ready]");
  await page.locator('button[data-conv="c_general"]').click();
  const channel = page.getByRole("region", { name: "#general" });
  await expect(channel).toBeVisible();
  return channel;
}

/* Sends `text` in #general, then delivers it back as message 3, with what the server adds to it. */
async function send(page: Page, text: string, added: Record<string, unknown> = {}) {
  const box = page.getByPlaceholder("Message #general");
  await box.fill(text);
  await box.press("Enter");
  await expect.poll(() => page.evaluate(() => (window as unknown as { fake: Fake }).fake.chatSent.length)).toBe(1);
  return page.evaluate(([text, added]) => {
    const fake = (window as unknown as { fake: Fake }).fake;
    fake.chatArrive("c_general", { id: "c_general:3", seq: 3, at: Date.now() / 1000, by: { kind: "person", sub: "u_david", handle: "david" },
      kind: "message", text, client_id: fake.data.chat.pending[0].client_id, ...(added as Record<string, unknown>) });
    return fake.chatSent[0].mentions.map((m) => m.sub);
  }, [text, added] as const);
}

test("asking @brindle gets a labelled answer in a thread, with its sources", async ({ page }) => {
  const channel = await general(page);
  const box = page.getByPlaceholder("Message #general");

  // The picker offers @here, @brindle and people: no session and no supervisor.
  await box.pressSequentially("@");
  const options = page.getByTestId("mention-list").getByRole("option");
  await expect(options).toHaveCount(6);
  expect((await options.evaluateAll((all) => all.map((o) => o.getAttribute("data-key")))).sort())
    .toEqual(["@here", "brindle", "u_ana", "u_david", "u_maya", "u_sam"]);

  const mentioned = await send(page, "@brindle what is left on the index rebuild?", { replies: 1 });
  expect(mentioned).toEqual(["brindle"]);
  await page.evaluate((plan) => {
    (window as unknown as { fake: Fake }).fake.chatArrive("c_general", { id: "c_general:3:1", seq: 1, root: 3, at: Date.now() / 1000,
      by: { kind: "brindle" }, kind: "brindle_answer", text: "Two milestones are left.", sources: [
        { kind: "plan", id: plan, title: "Search index rebuild", detail: "Building · 3 of 5 milestones", linked: true },
        { kind: "plan", id: "adoc_89abcdef0123456789abcdef", title: "Reindex cut-over runbook", detail: "Not shared with you", linked: false },
      ] });
  }, PLAN);

  await channel.locator('[data-testid="message-row"][data-seq="3"]').getByRole("button", { name: "1 reply" }).click();
  const answer = page.getByTestId("thread-panel").getByTestId("message-row").filter({ hasText: "Two milestones are left." });
  await expect(answer.getByTestId("ai-badge")).toBeVisible();

  await answer.getByTestId("sources-link").click();
  const sources = page.getByTestId("sources");
  const unshared = sources.locator('[data-testid="source"][data-linked="false"]');
  await expect(unshared).toContainText("Not shared with you");
  await expect(unshared.getByRole("button")).toHaveCount(0);

  // The linked plan opens the Library board with that plan lit.
  await sources.locator('[data-testid="source"][data-linked="true"]').getByRole("button").click();
  await expect(page.locator(`[data-card="${PLAN}"]`)).toHaveAttribute("data-focused", "true");
});

test("mentioning someone outside the channel offers to add them", async ({ page }) => {
  const channel = await general(page);
  await send(page, "@ana can you check the runbook?", { notices: [{ type: "not_member", sub: "u_ana", handle: "ana", offer: "add", sees_history: true }] });
  const notice = channel.locator('li[data-notice="not_member"]');
  await notice.getByTestId("notice-add").click();
  await expect(notice).toHaveAttribute("data-state", "added");
  expect(await page.evaluate(() => (window as unknown as { fake: Fake }).fake.data.chat.members.c_general.map((m) => m.sub))).toContain("u_ana");
});

test("a work request passed through @brindle reaches Sam's Inbox, and only Sam can accept it", async ({ page }) => {
  // David, who asked: the mentions go out, and the card has nothing for him to accept.
  const channel = await general(page);
  expect((await send(page, "@brindle can @sam run this")).sort()).toEqual(["brindle", "u_sam"]);
  const sent = channel.getByTestId("work-request");
  await expect(sent.locator('[data-via="brindle"]')).toBeVisible();
  await expect(sent.locator('[data-state="waiting-for"]')).toContainText("Sam");
  await expect(sent.getByRole("button", { name: "Accept" })).toHaveCount(0);

  // Sam: the Inbox row says who it came through, and the card has Accept.
  await page.goto("/shots/preview.html?scene=team-brindle-sam&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  const row = page.locator('[data-testid="chat-row"][data-kind="chat_work_request"]');
  await expect(row.locator('[data-via="brindle"]')).toBeVisible();
  await row.getByTestId("chat-row-show").click();
  await row.getByTestId("work-request").getByRole("button", { name: "Accept" }).click();
  await expect.poll(() => page.evaluate(() => (window as unknown as { fake: Fake }).fake.data.chat.requests[0].exchange.map((e) => `${e.type}:${e.by.sub}`)))
    .toEqual(["accepted:u_sam"]);
});

test("Settings has @brindle's Notifications row and, for an admin, its Organization rows", async ({ page }) => {
  await general(page);
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const told = page.getByRole("region", { name: "@brindle's messages to you" });
  await expect(told.getByRole("radio")).toHaveCount(2);

  await page.getByRole("tab", { name: "Organization" }).click();
  const brindle = page.getByTestId("org-setting-brindle_in_channels");
  await expect(brindle).toBeVisible();
  await expect(page.getByTestId("org-setting-git_locations")).toContainText("github.com/acme");

  // With Team chat off, the settings that depend on it can't be changed.
  const chat = page.getByTestId("org-setting-team_chat");
  await chat.getByRole("button", { name: "Change Team chat" }).click();
  await chat.getByRole("radio", { name: /^Off/ }).check();
  await chat.getByRole("button", { name: "Turn team chat off" }).click();
  await expect(page.locator('[data-state="chat-off"]')).toBeVisible();
  await expect(brindle.getByRole("button")).toBeDisabled();
});
