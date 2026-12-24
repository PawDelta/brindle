/* The @brindle journey in a real browser engine, over the fake daemon (shots/preview.html, scene in
   shots/teamBrindle.ts): David asks, @brindle answers; Sam gets the work request David passed through it.
   What the server does (answering, adding a notice) the test delivers as the daemon's chat link would. */

import { expect, test, type Page } from "@playwright/test";

type Passed = Record<string, unknown> & { request: string; seq: number; title: string; created_at: number; to: { sub: string };
  from: Record<string, unknown>; via: string };
type Fake = {
  chatSent: { conv: string; text: string; mentions: { handle: string; sub: string }[] }[];
  chatArrive(conv: string, message: Record<string, unknown>): void;
  publish(type: string, extra: Record<string, unknown>): void;
  data: { inbox: Record<string, unknown>[]; chat: {
    state: { me: { sub: string }; on: boolean };
    pending: { client_id: string; root: number | null }[];
    members: Record<string, { sub: string }[]>;
    requests: { request: string; exchange: { by: { sub: string }; type: string; text: string }[] }[];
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

/* Sends `text` in #general, then delivers it back as message 2, with what the server adds to it. */
async function send(page: Page, text: string, added: Record<string, unknown> = {}) {
  const box = page.getByPlaceholder("Message #general");
  await box.fill(text);
  await box.press("Enter");
  await expect.poll(() => page.evaluate(() => (window as unknown as { fake: Fake }).fake.chatSent.length)).toBe(1);
  return page.evaluate(([text, added]) => {
    const fake = (window as unknown as { fake: Fake }).fake;
    const key = fake.data.chat.pending[0].client_id;
    fake.chatArrive("c_general", { id: "c_general:2", seq: 2, at: Date.now() / 1000, by: { kind: "person", sub: "u_david", handle: "david" },
      kind: "message", text, client_id: key, ...(added as Record<string, unknown>) });
    return { key, text: fake.chatSent[0].text, mentions: fake.chatSent[0].mentions.map((m) => m.sub) };
  }, [text, added] as const);
}

/* What the server and the daemon's chat link deliver when @brindle passes a request on: the request, its card
   in #general, and for the person it names an Inbox row. */
async function passOn(page: Page, request: Passed) {
  await page.evaluate((request) => {
    const fake = (window as unknown as { fake: Fake }).fake;
    fake.data.chat.requests.push({ ...request, exchange: [] });
    fake.chatArrive("c_general", { id: `c_general:${request.seq}`, seq: request.seq, at: request.created_at, by: { kind: "brindle" },
      kind: "work_request", request: request.request, text: request.title });
    if (fake.data.chat.state.me.sub !== request.to.sub) return;
    const key = `chat-req:${request.request}`;
    fake.data.inbox.push({ kind: "chat_work_request", reason: "Asks for work", inbox_group: "needs_you", read: false, item_key: key,
      excerpt: request.title, from_person: true, chat: { key, org: "o_acme", conv: "c_general", conv_name: "general", seq: request.seq,
        request: request.request, waiting: true, sender: request.from, sender_kind: "person", via: request.via } });
    fake.publish("inbox.changed", {});
  }, request);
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
  // @here comes last, and Enter would not pick it or David.
  await expect(options.last()).toHaveAttribute("data-key", "@here");
  await expect(options.last()).toHaveAttribute("aria-selected", "false");
  await expect(options.and(page.locator('[data-key="u_david"]'))).toHaveAttribute("aria-selected", "false");
  await box.fill("");
  await box.pressSequentially("@zz");
  await expect(page.getByTestId("mention-none")).toHaveAttribute("data-none", "nobody");

  const mentioned = await send(page, "@brindle what is left on the index rebuild?", { replies: 1 });
  expect(mentioned.mentions).toEqual(["brindle"]);
  await page.evaluate((plan) => {
    (window as unknown as { fake: Fake }).fake.chatArrive("c_general", { id: "c_general:2:1", seq: 1, root: 2, at: Date.now() / 1000,
      by: { kind: "brindle" }, kind: "brindle_answer", text: "Two milestones are left.", sources: [
        { kind: "plan", id: plan, title: "Search index rebuild", detail: "Building · 3 of 5 milestones", linked: true },
        { kind: "plan", id: "adoc_89abcdef0123456789abcdef", title: "Reindex cut-over runbook", detail: "Not shared with you", linked: false },
      ] });
  }, PLAN);

  await channel.locator('[data-testid="message-row"][data-seq="2"]').getByRole("button", { name: "1 reply" }).click();
  const thread = page.getByTestId("thread-panel");
  const answer = thread.locator('[data-testid="message-row"][data-seq="1"]');
  await expect(answer.getByTestId("ai-badge")).toBeVisible();

  // A follow-up to @brindle stays in the thread.
  const reply = thread.getByRole("textbox");
  await reply.fill("@brindle and the cut-over?");
  await reply.press("Enter");
  await expect.poll(() => page.evaluate(() => {
    const fake = (window as unknown as { fake: Fake }).fake;
    return [fake.chatSent[1]?.mentions.map((m) => m.sub), fake.data.chat.pending.at(-1)?.root];
  })).toEqual([["brindle"], 2]);

  await answer.getByTestId("sources-link").click();
  const sources = page.getByTestId("sources");
  const unshared = sources.locator('[data-testid="source"][data-linked="false"]');
  await expect(unshared).toBeVisible();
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
  // David asks: nothing is there to answer until @brindle has passed it on.
  const channel = await general(page);
  await expect(channel.getByTestId("work-request")).toHaveCount(0);
  const asked = await send(page, "@brindle can @sam run this");
  expect([...asked.mentions].sort()).toEqual(["brindle", "u_sam"]);

  // The request made from that send, for the person it mentioned.
  const request: Passed = { request: `wr_${asked.key}`, kind: "work", state: "submitted", seq: 3, conv: "c_general",
    from: { kind: "person", sub: "u_david", handle: "david" }, to: { sub: asked.mentions.find((sub) => sub !== "brindle")! },
    title: asked.text, text: asked.text, about: { repo: "github.com/acme/search" }, allow: { write_files: false },
    created_at: Date.now() / 1000, waited: 0, open_question: false, version: 1, via: "brindle" };
  await passOn(page, request);
  const sent = channel.locator(`[data-testid="work-request"][data-request="${request.request}"]`);
  await expect(sent.locator('[data-via="brindle"]')).toBeVisible();
  await expect(sent.locator('[data-state="waiting-for"]')).toContainText("Sam");
  await expect(sent.getByRole("button", { name: "Accept" })).toHaveCount(0);

  // Sam's Inbox gets the same request, says who it came through, and the card has Accept.
  await page.goto("/shots/preview.html?scene=team-brindle-sam&theme=light&renderer=dom");
  await page.waitForSelector("html[data-ready]");
  await passOn(page, request);
  const row = page.locator(`[data-testid="chat-row"][data-request="${request.request}"]`);
  await expect(row.locator('[data-via="brindle"]')).toBeVisible();
  await row.getByTestId("chat-row-show").click();
  await row.getByTestId("work-request").getByRole("button", { name: "Accept" }).click();
  await expect.poll(() => page.evaluate((id) => (window as unknown as { fake: Fake }).fake.data.chat.requests
    .find((r) => r.request === id)!.exchange.map((e) => `${e.type}:${e.by.sub}`), request.request))
    .toEqual(["accepted:u_sam"]);

  // A second one he declines, with a reason that goes back.
  const second: Passed = { ...request, request: `${request.request}b`, seq: 4 };
  await passOn(page, second);
  const declined = page.locator(`[data-testid="chat-row"][data-request="${second.request}"]`);
  await declined.getByTestId("chat-row-show").click();
  await declined.getByTestId("work-request").getByRole("button", { name: "Decline" }).click();
  await declined.getByTestId("request-reject").getByRole("textbox").fill("not this week");
  await declined.locator('[data-action="request-reject-confirm"]').click();
  await expect.poll(() => page.evaluate((id) => (window as unknown as { fake: Fake }).fake.data.chat.requests
    .find((r) => r.request === id)!.exchange.map((e) => `${e.type}:${e.by.sub}:${e.text}`), second.request))
    .toEqual(["rejected:u_sam:not this week"]);
});

test("Settings has @brindle's Notifications row and, for an admin, its Organization rows", async ({ page }) => {
  await general(page);
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const told = page.getByRole("region", { name: "@brindle's messages to you" });
  await expect(told.getByRole("radio")).toHaveCount(2);

  await page.getByRole("tab", { name: "Organization" }).click();
  const brindle = page.getByTestId("org-setting-brindle_in_channels");
  await expect(brindle).toBeVisible();
  // Git locations are one per line; what was saved is what the panel reads back when opened again.
  const git = page.getByTestId("org-setting-git_locations");
  await git.getByRole("button", { name: "Change Git locations" }).click();
  await git.getByRole("textbox", { name: "Git locations" }).fill("github.com/acme\n  gitlab.com/acme-labs  \n\n");
  await git.getByRole("button", { name: "Save for everyone" }).click();
  await expect(git).toHaveAttribute("data-state", "reading");
  await page.getByRole("tab", { name: "Notifications" }).click();
  await page.getByRole("tab", { name: "Organization" }).click();
  await git.getByRole("button", { name: "Change Git locations" }).click();
  await expect(git.getByRole("textbox", { name: "Git locations" })).toHaveValue("github.com/acme\ngitlab.com/acme-labs");
  await git.getByRole("button", { name: "Cancel" }).click();

  // With Team chat off, the settings that depend on it can't be changed.
  const chat = page.getByTestId("org-setting-team_chat");
  await chat.getByRole("button", { name: "Change Team chat" }).click();
  await chat.getByRole("radio", { name: /^Off/ }).check();
  await chat.getByRole("button", { name: "Turn team chat off" }).click();
  await expect(page.locator('[data-state="chat-off"]')).toBeVisible();
  // The daemon's chat link then says chat is off, with no features: @brindle's row stays.
  await page.evaluate(() => {
    const fake = (window as unknown as { fake: Fake }).fake;
    fake.data.chat.state.on = false;
    fake.publish("chat.changed", { payload: { org: "o_acme", what: "state" } });
  });
  await expect(page.locator('button[data-conv="c_general"]')).toHaveCount(0);
  await expect(brindle.getByRole("button")).toBeDisabled();
});
