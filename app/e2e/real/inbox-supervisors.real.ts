/* The inbox-supervisors journey in a real browser over real daemons: the Inbox, mentions, threads, work
   requests, permission cards. Its use cases are this journey's in journeys.json; run it with
   `scripts/team_chat_browser_journey.py --journey inbox-supervisors`. Supervisors are not in chat, so the
   use cases that were theirs check that no screen offers or shows one.

   Each step is a test whose title, a string literal, is "<UC ids> [<mock-up screens>] <what is checked>"
   (as in team-chat.real.ts): the script finds the steps by their titles, statically, for the coverage check.
   A step that fails on a known finding ends its title with "(F-inbox-supervisors-<n>)", the finding's id in
   docs/design/team-chat/findings/inbox-supervisors.md (see findings/README.md).

   The steps do not run serially: a failed step does not skip the rest. Playwright starts a fresh worker
   after a failure (beforeAll opens both people's screens again), so each step makes what it needs itself,
   through the screens where a person would and through the driver (scripts/team_chat_journeys/
   inbox-supervisors.py) where no screen does. The driver runs no model: an outside agent is planner-bot with
   its own token, over the agent tools and A2A. Every screen the steps read is the app's, over the person's
   own daemon.

   The journey runs in parts, each against a server and daemons of its own (journeys.json's `parts`, as
   team-chat.real.ts does): the server allows a caller 120 signed-in calls a minute. */

import { writeFileSync } from "node:fs";
import { expect, test, type Browser, type BrowserContext, type Locator, type Page } from "@playwright/test";

type Who = "owner" | "member";

const appUrl = (who: Who) => `http://127.0.0.1:${process.env[`E2E_${who.toUpperCase()}_PORT`]}`;

async function drive<T>(action: string, body: Record<string, unknown>): Promise<T> {
  const got = await fetch(`${process.env.E2E_DRIVER}/${action}`, { method: "POST", body: JSON.stringify(body) });
  const answer = await got.json();
  if (!got.ok) throw new Error(`the driver's ${action}: ${answer.error ?? got.status}`);
  return answer as T;
}

async function open(browser: Browser, who: Who): Promise<{ context: BrowserContext; page: Page }> {
  const base = appUrl(who);
  // A person who has already decided on the first-launch demo offer (Onboarding/Demo.tsx readDemoOffered).
  const context = await browser.newContext({ baseURL: base,
    storageState: { cookies: [], origins: [{ origin: base, localStorage: [{ name: "brindle.demo.offered", value: "1" }] }] } });
  const page = await context.newPage();
  await page.goto("/");
  // The preset question and New session's walkthrough, skipped as anyone may (team-chat.real.ts's open).
  const skip = page.getByRole("button", { name: "Skip for now" });
  const inbox = sidebar(page).getByTestId("inbox-link");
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

const people: Partial<Record<Who, { context: BrowserContext; page: Page }>> = {};
const page = (who: Who) => people[who]!.page;
const tag = () => Math.random().toString(36).slice(2, 8);
const sidebar = (p: Page) => p.getByRole("complementary", { name: "Sidebar" });

const sidebarRow = (who: Who, conv: string): Locator => page(who).locator(`[data-testid="chat-groups"] button[data-conv="${conv}"]`);
const messageRow = (p: Page, text: string): Locator =>
  p.getByRole("log", { name: "Messages" }).getByTestId("message-row").filter({ hasText: text });
const chatRow = (p: Page, kind: string, text: string): Locator =>
  p.locator(`[data-testid="chat-row"][data-kind="${kind}"]`).filter({ hasText: text });

/* Nothing on `p`'s screen has any of these test ids (the screen is already showing what the step is on). */
async function absent(p: Page, ...ids: string[]) {
  for (const id of ids) await expect(p.getByTestId(id)).toHaveCount(0);
}

async function toInbox(who: Who): Promise<Page> {
  const p = page(who);
  await sidebar(p).getByTestId("inbox-link").click();
  await expect(p.getByTestId("inbox-queue")).toBeVisible();
  return p;
}

/* The app opened again (a reload lands on its start screen, with the sessions listed), and back to the Inbox,
   by way of Chat. */
async function reopen(who: Who): Promise<Page> {
  await page(who).reload();
  await sidebar(page(who)).locator('[data-place="chat"]').click();
  return toInbox(who);
}

/* Chat's lists, from the rail: the Inbox stands alone with none beside it, and another place may have the
   sidebar (accepting a request opens the session it starts, and the sidebar then lists Sessions). */
async function toChat(p: Page) {
  const chat = sidebar(p).locator('[data-place="chat"]');
  if ((await chat.getAttribute("aria-expanded")) !== "true") await chat.click();
}

/* A conversation from the sidebar's Chat lists. */
async function toConv(who: Who, conv: string): Promise<Page> {
  await toChat(page(who));
  const row = sidebarRow(who, conv);
  await row.click();
  await expect(row).toHaveAttribute("aria-current", "page");
  return page(who);
}

/* Write in a composer and send it with Enter, as a person does. */
async function type(composer: Locator, text: string) {
  const box = composer.locator("textarea");
  await box.fill(text);
  await box.press("Enter");
}

/* Type "@<query>" in the open conversation's composer and pick the person `handle` from the picker (`kind`: a
   member of the conversation, or someone outside it), then the words. */
async function mentionAndSend(p: Page, query: string, handle: string, words: string, kind: "member" | "outside" = "member") {
  const box = p.getByTestId("composer").locator("textarea");
  await box.click();
  await box.pressSequentially(`@${query}`);
  await p.getByTestId("mention-list").locator(`[role="option"][data-mention="${kind}"]`).filter({ hasText: `@${handle}` }).click();
  await box.pressSequentially(words);
  await box.press("Enter");
}

/* A channel of the owner's with the member in it (private), shown in both sidebars. */
const handles: Record<Who, string> = { owner: "owner", member: "member" };

async function room(opts: { members?: string[]; visibility?: string } = {}): Promise<string> {
  const made = await drive<{ conv: string; handles: Record<Who, string> }>("room", { name: `is-${tag()}`, ...opts });
  const conv = made.conv;
  Object.assign(handles, made.handles);
  await expect(sidebarRow("owner", conv)).toHaveCount(1);
  if ((opts.members ?? ["member"]).includes("member")) await expect(sidebarRow("member", conv)).toHaveCount(1);
  return conv;
}

/* The rows of one Inbox section, chat rows and the queue's own, in the order shown. */
const sectionRows = (p: Page, section: "inbox-waiting" | "inbox-team") =>
  p.getByTestId(section).locator('[data-testid="chat-row"], [data-testid="inbox-row"]');

/* Two mentions by the owner live in Chat; the owner's plan offer and planner-bot's work request
   remain in Needs you (UC-26, UC-29, UC-83). */
async function seedInbox(): Promise<{ conv: string; other: string; words: Record<string, string> }> {
  const conv = await room();
  const other = await room();
  const words = { mention: `is the tokenizer landing ${tag()}`, take: `Take the billing plan ${tag()}`,
                  also: `the layout is drafted ${tag()}`, agent: `Add a dry-run flag ${tag()}` };
  await drive("ask-teammate", { conv, title: words.take });
  await drive("post", { who: "owner", conv, text: `@member ${words.mention}`, to: ["member"] });
  await drive("post", { who: "owner", conv: other, text: `@member ${words.also}`, to: ["member"] });
  await drive("agent", { conv, title: words.agent });
  const p = await toInbox("member");
  await expect(p.getByTestId("inbox-queue")).toContainText(words.take);
  await expect(p.getByTestId("inbox-queue")).toContainText(words.agent);
  await toConv("member", conv);
  await expect(messageRow(p, words.mention)).toHaveCount(1);
  await toConv("member", other);
  await expect(messageRow(p, words.also)).toHaveCount(1);
  await toInbox("member");
  return { conv, other, words };
}

test.describe.configure({ mode: "default" });

test.beforeAll(async ({ browser }) => {
  people.owner = await open(browser, "owner");
  people.member = await open(browser, "member");
});

/* A failed step keeps both people's screens, for its finding's evidence. */
test.afterEach(async ({}, info) => {
  if (info.status === info.expectedStatus) return;
  for (const who of ["owner", "member"] as const) {
    const p = people[who]?.page;
    if (p && !p.isClosed()) await p.screenshot({ path: info.outputPath(`${who}.png`) }).catch(() => undefined);
  }
  // The owner's Claude Code session's terminal, where a step used it.
  if (migrating) {
    const pane = await drive<{ text: string }>("pane", { agent: migrating.agent }).catch((e: Error) => ({ text: String(e) }));
    writeFileSync(info.outputPath("pane.txt"), pane.text);
  }
});

test.afterAll(async () => {
  for (const who of ["owner", "member"] as const) await people[who]?.context.close();
});

const PART = process.env.E2E_PART ?? "";
function step(part: 1 | 2 | 3 | 4 | 5, title: string, body: () => Promise<void>) {
  if (!PART || PART === String(part)) test(title, body);
}

/* ---- Part 1: the Inbox's rows, headings, filter ---- */

/* The owner's direct conversation with the member, opened from New message (a second start opens the same
   one), and a message of the owner's in it: the conversation's id. */
async function directMessage(words: string): Promise<string> {
  const owner = page("owner");
  await toChat(owner);
  await owner.getByRole("button", { name: "New message" }).click();
  const form = owner.getByTestId("create-channel");
  const picker = form.getByTestId("principal-picker");
  await picker.getByRole("searchbox").fill("member");
  await expect(picker.getByRole("combobox").locator('option[value="person:member"]')).toHaveCount(1);
  await picker.getByRole("combobox").selectOption("person:member");
  await picker.getByRole("button", { name: "Add" }).click();
  await form.getByRole("button", { name: "Start" }).click();
  const opened = owner.getByRole("list", { name: "Direct messages" }).locator('button[aria-current="page"]');
  await expect(opened).toHaveCount(1);
  await type(owner.getByTestId("composer"), words);
  await expect(messageRow(owner, words)).toHaveCount(1);
  return (await opened.getAttribute("data-conv"))!;
}

const directRow = (p: Page, dm: string) => p.locator(`[data-testid="chat-row"][data-kind="chat_direct"][data-key*="${dm}"]`);

step(1, "UC-28 [inbox, sidebar] the owner's direct message stays out of the member's Inbox and opens from Direct messages", async () => {
  const words = `the index is rebuilt ${tag()}`;
  const dm = await directMessage(words);
  const member = page("member");
  await toChat(member);
  await member.getByRole("list", { name: "Direct messages" }).locator(`button[data-conv="${dm}"]`).click();
  await expect(messageRow(member, words)).toHaveCount(1);
  await toInbox("member");
  await expect(directRow(member, dm)).toHaveCount(0);
  await expect(member.getByTestId("inbox-queue")).not.toContainText(words);
});

step(1, "UC-27 [sidebar] the owner's direct conversation stays out of the Inbox and shows both messages in Chat", async () => {
  const first = `the index is rebuilt ${tag()}`;
  const dm = await directMessage(first);
  const member = page("member");
  const conversation = member.getByRole("list", { name: "Direct messages" }).locator(`button[data-conv="${dm}"]`);
  await toChat(member);
  await conversation.click();
  await expect(messageRow(member, first)).toHaveCount(1);
  await toInbox("member");
  await expect(directRow(member, dm)).toHaveCount(0);
  await expect(member.getByTestId("inbox-queue")).not.toContainText(first);
  const second = `about the version byte ${tag()}`;
  await type(page("owner").getByTestId("composer"), second);
  await expect(messageRow(page("owner"), second)).toHaveCount(1);
  await toChat(member);
  await conversation.click();
  await expect(messageRow(member, first)).toHaveCount(1);
  await expect(messageRow(member, second)).toHaveCount(1);
  await toInbox("member");
  await expect(member.getByTestId("inbox-queue")).not.toContainText(second);
});

step(1, "UC-29 [inbox, sidebar] the headings' counts agree with the sidebar's Inbox number, a person's work request precedes an outside agent's, and the first-use hint stays dismissed", async () => {
  const { words } = await seedInbox();
  const member = page("member");
  // Needs you supplies the work-request total shown by the Inbox badge.
  const n = Number(await member.getByTestId("waiting-count").textContent());
  expect(n).toBeGreaterThanOrEqual(2);
  await expect(sectionRows(member, "inbox-waiting")).toHaveCount(n);
  await expect(sidebar(member).getByTestId("inbox-badge")).toHaveText(String(n));

  const waiting = sectionRows(member, "inbox-waiting");
  const take = waiting.and(chatRow(member, "chat_work_request", words.take));
  const agent = waiting.and(chatRow(member, "chat_work_request", words.agent));
  await expect(take.or(agent)).toContainText([words.take, words.agent]);

  // The first-use hint: there until Got it, and gone once the app is opened again.
  const hint = member.getByTestId("chat-hint");
  await expect(hint).toBeVisible();
  await hint.getByRole("button").click();
  await expect(hint).toHaveCount(0);
  await reopen("member");
  await expect(member.getByTestId("chat-hint")).toHaveCount(0);
});

step(1, "UC-26 [inbox, sidebar] requests remain in the Inbox while mentions stay out and open from Chat", async () => {
  const { conv, words } = await seedInbox();
  const member = page("member");
  await absent(member, "inbox-filter");
  await expect(member.getByRole("combobox", { name: "Filter Inbox by session" })).toBeVisible();
  await expect(chatRow(member, "chat_mention", words.mention)).toHaveCount(0);
  await expect(chatRow(member, "chat_work_request", words.agent)).toHaveAttribute("data-from", "agent");
  await toConv("member", conv);
  await expect(messageRow(member, words.mention)).toHaveCount(1);
  await expect(member.locator('[data-testid="chat-row"][data-from="own_supervisor"]')).toHaveCount(0);
});

step(1, "UC-83 [inbox, sidebar] an old sender filter leaves requests available and mentions reachable in Chat after reload", async () => {
  const { words } = await seedInbox();
  // The owner receives the member's mention in Chat, outside Inbox.
  const { conv } = await drive<{ conv: string }>("room", { name: `is-${tag()}` });
  const said = `a note for the owner ${tag()}`;
  await drive("post", { who: "member", conv, text: `@owner ${said}`, to: ["owner"] });
  const owner = await toConv("owner", conv);
  await expect(messageRow(owner, said)).toHaveCount(1);
  await toInbox("owner");
  await expect(chatRow(owner, "chat_mention", said)).toHaveCount(0);
  await expect(owner.getByTestId("inbox-queue")).not.toContainText(said);
  await toConv("owner", conv);
  await expect(messageRow(owner, said)).toHaveCount(1);

  const member = page("member");
  await member.evaluate(() => localStorage.setItem("brindle.inbox.filter:member", "agents"));
  await reopen("member");
  await absent(member, "inbox-filter");
  await expect(chatRow(member, "chat_work_request", words.take)).toHaveCount(1);
  await expect(chatRow(member, "chat_work_request", words.agent)).toHaveCount(1);
  await expect(chatRow(member, "chat_mention", words.mention)).toHaveCount(0);
  await expect(chatRow(member, "chat_mention", words.also)).toHaveCount(0);

  await reopen("owner");
  await expect(chatRow(owner, "chat_mention", said)).toHaveCount(0);
  await toConv("owner", conv);
  await expect(messageRow(owner, said)).toHaveCount(1);
});

/* ---- Part 2: mentions and the picker ---- */

step(2, "UC-20 [picker] typing @memb offers the member, a person, and no session: there is no @member.<tag> to pick", async () => {
  const conv = await room();
  const owner = await toConv("owner", conv);
  const box = owner.getByTestId("composer").locator("textarea");
  await box.click();
  await box.pressSequentially("@memb");
  const list = owner.getByTestId("mention-list");
  await expect(list.locator('[role="option"][data-mention="member"]').filter({ hasText: `@${handles.member}` })).toHaveCount(1);
  const kinds = await list.locator('[role="option"]').evaluateAll((els) => els.map((e) => (e as HTMLElement).dataset.mention ?? ""));
  for (const k of kinds) expect(["here", "member", "outside"]).toContain(k);
  await box.pressSequentially("er.");
  await expect(list).toHaveCount(0);
  await box.fill("");
});

step(2, "UC-21 [picker] typing narrows the picker to the names that match, and a name that matches no one closes it", async () => {
  const conv = await room();
  const owner = await toConv("owner", conv);
  const box = owner.getByTestId("composer").locator("textarea");
  await box.click();
  await box.pressSequentially("@");
  const options = owner.getByTestId("mention-list").locator('[role="option"]');
  await expect(options.filter({ hasText: `@${handles.member}` })).toHaveCount(1);
  await box.pressSequentially("memb");
  await expect(options).toHaveCount(1);
  await box.pressSequentially("zz");
  await expect(owner.getByTestId("mention-list")).toHaveCount(0);
  await box.fill("");
});

step(2, "UC-22 [channel, sidebar] mentioning a non-member stays out of Inbox; adding them makes the channel and mention available in Chat", async () => {
  const conv = await room({ members: [] });
  const owner = await toConv("owner", conv);
  const words = `can you look at the cache ${tag()}`;
  await mentionAndSend(owner, "memb", handles.member, ` ${words}`, "outside");
  const line = messageRow(owner, words).locator("li[data-notice]");
  await expect(line).toHaveAttribute("data-notice", "not_member");
  await expect(line.locator('[data-field="history"]')).toBeVisible();

  // The member's screen: no channel, no Inbox row.
  const member = await toInbox("member");
  await expect(sidebarRow("member", conv)).toHaveCount(0);
  await expect(chatRow(member, "chat_mention", words)).toHaveCount(0);

  // Add them: the member has the channel and can reach the mention in Chat.
  await line.getByTestId("notice-add").click();
  await expect(line).toHaveAttribute("data-state", "added");
  await expect(sidebarRow("member", conv)).toHaveCount(1);
  await expect(chatRow(member, "chat_mention", words)).toHaveCount(0);
  await toConv("member", conv);
  await expect(messageRow(member, words)).toHaveCount(1);
  await toInbox("member");
  await expect(chatRow(member, "chat_mention", words)).toHaveCount(0);
  await expect(member.getByTestId("inbox-queue")).not.toContainText(words);
});

step(2, "UC-23 [inbox, channel] a mention stays out of the owner's Inbox; no session is offered to pass it on to, and the channel says nothing was passed", async () => {
  const conv = await room();
  const member = await toConv("member", conv);
  const words = `can the rewrite keep the old doc ids ${tag()}`;
  await mentionAndSend(member, "own", handles.owner, words);
  await expect(messageRow(member, words)).toHaveCount(1);

  const owner = await toConv("owner", conv);
  await expect(messageRow(owner, words)).toHaveCount(1);
  await toInbox("owner");
  await expect(chatRow(owner, "chat_mention", words)).toHaveCount(0);
  await expect(owner.getByTestId("inbox-queue")).not.toContainText(words);
  await toConv("owner", conv);
  await expect(messageRow(owner, words)).toHaveCount(1);
  await absent(owner, "pass-on");
  await expect(messageRow(member, words).locator("[data-passed]")).toHaveCount(0);
});

/* ---- Part 3: the channel and its threads ---- */

step(3, "UC-18, UC-19, UC-32, UC-39 [ask, tell, transcript, channel] a channel has no Active work, Check status, Tell, supervisor chip or transcript on either screen, and a name on a message opens that person's card", async () => {
  const conv = await room();
  const said = `the cache is warm ${tag()}`;
  await type((await toConv("owner", conv)).getByTestId("composer"), said);
  for (const who of ["owner", "member"] as const) {
    const p = await toConv(who, conv);
    await expect(messageRow(p, said)).toHaveCount(1);
    await absent(p, "active-work-toggle", "work-status", "work-tell", "supervisor-chip", "read-only-surface");
  }
  const member = page("member");
  await messageRow(member, said).locator('button[aria-haspopup="dialog"]').click();
  await expect(member.getByTestId("person-card")).toBeVisible();
  await absent(member, "read-only-surface");
});

step(3, "UC-40 [thread, inbox] a threaded mention stays out of Inbox and opens from Chat; the member's answer shows in the owner's thread", async () => {
  const conv = await room();
  const first = `every segment swap publishes a generation number ${tag()}`;
  const { seq } = await drive<{ seq: number }>("post", { who: "owner", conv, text: first });
  const member = await toConv("member", conv);
  const row = messageRow(member, first);
  await expect(row).toHaveCount(1);
  const question = `does the reader drop older generations ${tag()}`;
  await drive("post", { who: "owner", conv, root: seq, text: `@${handles.member} ${question}?`, to: ["member"] });
  await expect(row.getByTestId("reply-box")).toHaveAttribute("data-count", "1");
  await row.getByTestId("reply-box").click();
  const thread = member.getByTestId("thread-panel");
  await expect(thread.getByRole("log", { name: "Replies" })).toContainText(question);
  await member.getByRole("button", { name: "Close thread" }).click();

  await toInbox("member");
  await expect(chatRow(member, "chat_mention", question)).toHaveCount(0);
  await expect(member.getByTestId("inbox-queue")).not.toContainText(question);
  await toConv("member", conv);
  await row.getByTestId("reply-box").click();
  await expect(thread.getByRole("log", { name: "Replies" })).toContainText(question);
  const answer = `yes, on each lookup ${tag()}`;
  await type(thread.getByTestId("thread-composer"), answer);
  await expect(thread.getByRole("log", { name: "Replies" })).toContainText(answer);
  await member.getByRole("button", { name: "Close thread" }).click();

  const owner = await toConv("owner", conv);
  await messageRow(owner, first).getByTestId("reply-box").click();
  await expect(owner.getByTestId("thread-panel").getByRole("log", { name: "Replies" })).toContainText(answer);
  await owner.getByRole("button", { name: "Close thread" }).click();
});

/* ---- Part 5: the owner's session and permission requests ---- */

/* A Claude Code session of the owner's, on their machine, in a checkout the channel links: its Claude Code is
   the scripted stand-in (journeys.json's scripted_claude, tests/fixtures/scripted_claude/inbox-supervisors.json),
   which asks to run HELD, held by brindle's hook for the owner's answer, then waits.
   One for the part (the driver's /migration), started by the first step that needs it. */
// A push to a remote's default branch: what the owner's preset (autonomous) still asks about. The remote,
// staging, is a local bare copy (the driver's /migration): letting it run pushes nowhere real.
const HELD = "git push staging HEAD:main";
let migrating: { conv: string; agent: string } | null = null;
async function migration(): Promise<{ conv: string; agent: string }> {
  migrating = await drive<{ conv: string; agent: string }>("migration", {});
  await expect(sidebarRow("owner", migrating.conv)).toHaveCount(1);
  await expect(sidebarRow("member", migrating.conv)).toHaveCount(1);
  return migrating;
}

const paneText = async (agent: string) => (await drive<{ text: string }>("pane", { agent })).text;

// Its Inbox card: the row's headline says the session wants to push.
const permissionRow = (p: Page) => p.locator('[data-testid="inbox-row"][data-kind="permission"]');
// The card is the body of its row in the queue: open the row to see it.
const permissionCard = (p: Page) => permissionRow(p).getByTestId("permission-card");
async function openPermission(p: Page) {
  await expect(permissionRow(p)).toHaveCount(1);
  if (!(await permissionCard(p).count())) await permissionRow(p).getByTestId("row-summary").click();
  await expect(permissionCard(p)).toHaveCount(1);
  await expect(permissionRow(p)).toContainText("wants to push");
}

step(5, "UC-24, UC-25 [permission, inbox, transcript] a session waiting on its owner's yes has its request in the owner's Inbox and nowhere on the member's screen: no Active work, no transcript, no answer buttons", async () => {
  const { conv } = await migration();
  const member = await toConv("member", conv);
  await expect(member.getByTestId("channel-header")).toBeVisible();
  await absent(member, "active-work-toggle", "read-only-surface", "permission-card");
  const owner = await toInbox("owner");
  await openPermission(owner);
  await toInbox("member");
  await expect(permissionCard(member)).toHaveCount(0);
  await expect(member.locator('[data-kind="permission"]').filter({ hasText: HELD })).toHaveCount(0);
});

step(5, "UC-24 [permission, inbox] the owner's Inbox card for the request has Deny and Allow; Later moves it to Later, still answerable once brought back; Allow lets the session go on", async () => {
  const { conv, agent } = await migration();
  const owner = await toInbox("owner");
  await openPermission(owner);
  // Allow (keep the approval) shows where the org's policy lets members keep one, as the driver set it.
  for (const name of ["Deny", "Allow"]) await expect(permissionCard(owner).getByRole("button", { name, exact: true })).toHaveCount(1);
  await permissionRow(owner).getByTestId("row-later").click();
  await owner.getByTestId("later-menu").getByRole("menuitem").first().click();
  // Away and back (in the app: a reload would drop the app's link to the daemon, which holds the request
  // only while an app is there to answer it): still under Later.
  await toConv("owner", conv);
  await toInbox("owner");
  await expect(permissionRow(owner)).toHaveCount(0);
  await owner.getByTestId("inbox-later").locator("summary").click();
  await owner.getByTestId("inbox-later").getByRole("button", { name: "Bring back" }).click();
  await openPermission(owner);
  await permissionCard(owner).getByRole("button", { name: "Allow", exact: true }).click();
  await expect(permissionCard(owner)).toHaveCount(0);
  await expect.poll(() => paneText(agent)).toContain("Pushed the migration to main.");
});

step(5, "UC-65, UC-66 [session, inbox, channel] a teammate's mention stays out of the owner's Inbox, opens in Chat and never reaches their Claude Code session's terminal", async () => {
  const { conv, agent } = await migration();
  // Past its held command (the step before answers it on screen; here only if that did not).
  await drive("allow", { agent });
  await expect.poll(() => paneText(agent)).toContain("Pushed the migration to main.");
  const member = await toConv("member", conv);
  const note = `leave production alone ${tag()}`;
  await mentionAndSend(member, "own", handles.owner, note);
  await expect(messageRow(member, note)).toHaveCount(1);
  await toConv("owner", conv);
  await expect(messageRow(page("owner"), note)).toHaveCount(1);
  const owner = await toInbox("owner");
  await expect(chatRow(owner, "chat_mention", note)).toHaveCount(0);
  await expect(owner.getByTestId("inbox-queue")).not.toContainText(note);
  expect(await paneText(agent)).not.toContain(note);
  await absent(member, "work-tell");
});

/* ---- Part 4: work requests ---- */

/* The member's Inbox row for a request, and its card in the channel. */
const requestRow = (p: Page, request: string) => p.locator(`[data-testid="chat-row"][data-kind="chat_work_request"][data-request="${request}"]`);
const requestCard = (p: Page, request: string) => p.locator(`[data-testid="work-request"][data-request="${request}"]`);

step(4, "UC-31 [inbox, a2a] planner-bot's work request is the member's Inbox card, waiting, with what it asks; Show opens it with Accept and Reject; the owner's Inbox has no such card", async () => {
  const conv = await room();
  const title = `Add a dry-run flag to the migration ${tag()}`;
  const { request } = await drive<{ request: string }>("agent", { conv, title, text: "Add --dry-run to scripts/migrate_index.py." });
  const member = await toInbox("member");
  const row = requestRow(member, request);
  await expect(row).toHaveAttribute("data-state", "waiting");
  await expect(row).toHaveAttribute("data-from", "agent");
  await expect(row).toContainText(title);
  // The first waiting row opens by itself when the Inbox does.
  const summary = row.getByTestId("row-summary");
  if (await summary.getAttribute("aria-expanded") !== "true") await summary.click();
  const card = row.getByTestId("work-request");
  await expect(card).toHaveAttribute("data-state", "submitted");
  await expect(card).toContainText("--dry-run");
  await expect(card.getByRole("button", { name: "Accept" })).toHaveCount(1);
  await expect(card.getByRole("button", { name: "Decline" })).toHaveCount(1);
  const owner = await toInbox("owner");
  await expect(requestRow(owner, request)).toHaveCount(0);
});

step(4, "UC-42 [a2a, inbox] Reject asks why; the reason goes back to planner-bot and shows in the exchange list", async () => {
  const conv = await room();
  const title = `Bump the parser ${tag()}`;
  const { request } = await drive<{ request: string }>("agent", { conv, title });
  const member = await toConv("member", conv);
  const card = requestCard(member, request);
  await expect(card).toHaveAttribute("data-state", "submitted");
  await card.getByRole("button", { name: "Decline" }).click();
  const form = card.getByTestId("request-reject");
  await expect(form).toBeVisible();
  const reason = `Not this sprint ${tag()}`;
  await form.getByRole("textbox").fill(reason);
  await form.getByRole("button", { name: "Decline" }).click();
  await expect(card).toHaveAttribute("data-state", "rejected");
  // The exchange list, on the request's page.
  await messageRow(member, title).getByRole("button", { name: "Open" }).click();
  const page_ = member.getByTestId("work-request-page");
  await expect(page_.getByTestId("request-exchange").locator('[data-exchange="rejected"]')).toContainText(reason);
  // planner-bot's own view: rejected, with the reason.
  const task = await drive<Record<string, unknown>>("a2a", { conv, request, op: "get" });
  expect(JSON.stringify(task)).toContain(reason);
  expect(JSON.stringify((task as { status?: unknown }).status ?? task)).toMatch(/REJECTED/);
});

step(4, "UC-43 [a2a] planner-bot withdraws its request: the member's card shows it withdrawn, with nothing left to do", async () => {
  const conv = await room();
  const title = `Rename the flag ${tag()}`;
  const { request } = await drive<{ request: string }>("agent", { conv, title });
  const member = await toConv("member", conv);
  const card = requestCard(member, request);
  await expect(card.getByRole("button", { name: "Accept" })).toHaveCount(1);
  // planner-bot's own view: canceled, so what follows is the member's screen catching up.
  const task = await drive<{ status?: { state?: string } }>("a2a", { conv, request, op: "cancel" });
  expect(task.status?.state).toBe("TASK_STATE_CANCELED");
  // The member's open channel follows it; checked softly, then again once they open the channel afresh.
  await expect.soft(card).toHaveAttribute("data-state", "canceled");
  await reopen("member");
  await toConv("member", conv);
  await expect(card).toHaveAttribute("data-state", "canceled");
  await expect(card.getByRole("button", { name: /^(Accept|Decline)$/ })).toHaveCount(0);
  await messageRow(member, title).getByRole("button", { name: "Open" }).click();
  await expect(member.getByTestId("work-request-page").getByTestId("request-exchange").locator('[data-exchange="deleted"]')).toHaveCount(1);
});

step(4, "UC-44 [a2a] the member's clarifying question and planner-bot's answer show in the exchange list", async () => {
  const conv = await room();
  const title = `Upgrade the tokenizer ${tag()}`;
  const { request } = await drive<{ request: string }>("agent", { conv, title });
  const question = `Which version: 2.4 or 3.0? ${tag()}`;
  await drive("request-act", { who: "member", request, action: "question", text: question });
  const member = await toConv("member", conv);
  await messageRow(member, title).getByRole("button", { name: title, exact: true }).click();
  const shown = member.getByTestId("work-request-page");
  await expect(shown.getByTestId("request-open-question")).toBeVisible();
  await expect(shown.getByTestId("request-exchange").locator('[data-exchange="question"]')).toContainText(question);
  const answer = `2.4; 3.0 is next quarter ${tag()}`;
  // Before the answer planner-bot's task waits on its input; after it, no longer.
  const asked = await drive<{ status?: { state?: string } }>("a2a", { conv, request, op: "get" });
  expect(asked.status?.state).toBe("TASK_STATE_INPUT_REQUIRED");
  await drive("a2a", { conv, request, op: "answer", text: answer });
  const answered = await drive<{ status?: { state?: string } }>("a2a", { conv, request, op: "get" });
  expect(answered.status?.state).toBe("TASK_STATE_SUBMITTED");
  // The open page follows it; checked softly, then again once the member opens it afresh.
  await expect.soft(shown.getByTestId("request-exchange").locator('[data-exchange="answer"]')).toContainText(answer);
  await reopen("member");
  await toConv("member", conv);
  await messageRow(member, title).getByRole("button", { name: title, exact: true }).click();
  await expect(shown.getByTestId("request-exchange").locator('[data-exchange="answer"]')).toContainText(answer);
  await expect(shown.getByTestId("request-open-question")).toHaveCount(0);
});

step(4, "UC-41 [a2a] accepting planner-bot's request starts a session under the restricted preset, and the exchange list follows it to finished", async () => {
  // planner-bot asks the owner, whose machine has a checkout the channel links (a Claude Code session of
  // theirs there, the scripted stand-in), to start the session in.
  const { conv } = await migration();
  const title = `Add a changelog entry ${tag()}`;
  const { request } = await drive<{ request: string }>("agent", { conv, title, to: "owner" });
  const owner = await toConv("owner", conv);
  await requestCard(owner, request).getByRole("button", { name: title, exact: true }).click();
  const accept = owner.getByTestId("work-request-page").getByTestId("work-request").getByRole("button", { name: "Accept" });
  await expect(accept).toBeEnabled();
  // Accept starts the session from origin/main as just fetched. The checkout's origin is
  // github.com/acme/search, which the harness serves from a local repository (stand_in_origin).
  await accept.click();
  // Accept opens the session it started, which runs under the restricted preset; planner-bot sees its task
  // worked on.
  await expect(owner.getByTestId("work-request-page")).toHaveCount(0);
  const started = await drive<{ agent: string; preset: string }>("started", { request });
  expect(started.preset).toBe("restricted");
  // Its terminal is up, and planner-bot's request has been handed to it.
  await expect.poll(() => paneText(started.agent)).toContain(title);
  await expect.poll(async () => (await drive<{ status?: { state?: string } }>("a2a", { conv, request, op: "get" })).status?.state).toBe("TASK_STATE_WORKING");
  // The member's channel follows it: working, then finished with its summary in the exchange list.
  const member = await toConv("member", conv);
  await expect(requestCard(member, request)).toHaveAttribute("data-state", "working");
  const done = `Added the 0.7 entry ${tag()}`;
  await drive("request-act", { who: "owner", request, action: "complete", expect: "working", summary: done });
  // The member's open channel follows it; checked softly, then again once they open the channel afresh.
  await expect.soft(requestCard(member, request)).toHaveAttribute("data-state", "completed");
  await reopen("member");
  await toConv("member", conv);
  await expect(requestCard(member, request)).toHaveAttribute("data-state", "completed");
  await messageRow(member, title).getByRole("button", { name: "Open" }).click();
  await expect(member.getByTestId("work-request-page").getByTestId("request-exchange").locator('[data-exchange="summary"]')).toContainText(done);
  const task = await drive<{ status?: { state?: string } }>("a2a", { conv, request, op: "get" });
  expect(task.status?.state).toBe("TASK_STATE_COMPLETED");
});

step(4, "UC-53 [channel] the owner asks the member to take two plans; the member rejects one with a reason the owner reads on its card and page, and the other still waits; no supervisor is on either", async () => {
  const conv = await room();
  const first = `Take the lookup plan ${tag()}`;
  const one = await drive<{ request: string }>("ask-teammate", { conv, title: first });
  const second = `Take the eviction plan ${tag()}`;
  const two = await drive<{ request: string }>("ask-teammate", { conv, title: second });

  // The member rejects the second with a reason; the owner's card reads it.
  const member = await toConv("member", conv);
  const theirs = requestCard(member, two.request);
  await theirs.getByRole("button", { name: "Decline" }).click();
  await absent(member, "supervisor-chip");
  const reason = `I'm on the parser this sprint ${tag()}`;
  await theirs.getByTestId("request-reject").getByRole("textbox").fill(reason);
  await theirs.getByTestId("request-reject").getByRole("button", { name: "Decline" }).click();
  await expect(theirs).toHaveAttribute("data-state", "rejected");
  const owner = await toConv("owner", conv);
  await expect(requestCard(owner, two.request)).toHaveAttribute("data-state", "rejected");
  await messageRow(owner, second).getByRole("button", { name: "Open" }).click();
  await expect(owner.getByTestId("work-request-page").getByTestId("request-exchange")).toContainText(reason);
  // The first, not acted on, still waits for the member.
  await toConv("member", conv);
  await expect(requestCard(member, one.request)).toHaveAttribute("data-state", "submitted");
});

step(4, "UC-53 [channel] the owner deletes their work request to the member from its card; the member's card shows it withdrawn", async () => {
  const conv = await room();
  const first = `Take the lookup plan ${tag()}`;
  const one = await drive<{ request: string }>("ask-teammate", { conv, title: first });
  const member = await toConv("member", conv);
  await expect(requestCard(member, one.request)).toHaveAttribute("data-state", "submitted");
  const owner = await toConv("owner", conv);
  const del = requestCard(owner, one.request).locator('[data-action="request-delete"]');
  await expect(del).toHaveCount(1);
  await del.click();
  await expect(requestCard(member, one.request)).toHaveAttribute("data-state", "canceled");
});
