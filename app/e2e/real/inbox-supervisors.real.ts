/* The inbox-supervisors journey in a real browser over real daemons: the Inbox, mentions, supervisor posts,
   questions and work requests, permission cards. Its use cases are this journey's in journeys.json; run it
   with `scripts/team_chat_browser_journey.py --journey inbox-supervisors`.

   Each step is a test whose title, a string literal, is "<UC ids> [<mock-up screens>] <what is checked>"
   (as in team-chat.real.ts): the script finds the steps by their titles, statically, for the coverage check.
   A step that fails on a known finding ends its title with "(F-inbox-supervisors-<n>)", the finding's id in
   docs/design/team-chat/findings/inbox-supervisors.md (see findings/README.md).

   The steps do not run serially: a failed step does not skip the rest. Playwright starts a fresh worker
   after a failure (beforeAll opens both people's screens again), so each step makes what it needs itself,
   through the screens where a person would and through the driver (scripts/team_chat_journeys/
   inbox-supervisors.py) where no screen does. The driver runs no model: a supervisor session is the owner's or the
   member's device sending what s2's uploader sends (its status, its masked log) and what s2's verbs send
   (a typed post as the session, a work request, a question on a request), to the server's own routes; an
   outside agent is planner-bot with its own token, over the agent tools and A2A. Every screen the steps read
   is the app's, over the person's own daemon.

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

async function toInbox(who: Who): Promise<Page> {
  const p = page(who);
  await sidebar(p).getByTestId("inbox-link").click();
  await expect(p.getByTestId("inbox-queue")).toBeVisible();
  return p;
}

/* The app opened again (a reload lands on its start screen), and back to the Inbox. */
async function reopen(who: Who): Promise<Page> {
  await page(who).reload();
  return toInbox(who);
}

async function toConv(who: Who, conv: string): Promise<Page> {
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

/* The picker's option for a supervisor session, by its tag. */
const sessionOption = (list: Locator, s: { tag: string }) => list.locator('[role="option"][data-mention="supervisor"]').filter({ hasText: `.${s.tag}` });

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

async function room(opts: { members?: string[]; visibility?: string; link?: boolean } = {}): Promise<string> {
  const made = await drive<{ conv: string; handles: Record<Who, string> }>("room", { name: `is-${tag()}`, ...opts });
  const conv = made.conv;
  Object.assign(handles, made.handles);
  await expect(sidebarRow("owner", conv)).toHaveCount(1);
  if ((opts.members ?? ["member"]).includes("member")) await expect(sidebarRow("member", conv)).toHaveCount(1);
  return conv;
}

interface Session { session: string; tag: string; address: string; sub: string; handle: string; device: string }

const supervisor = (body: Record<string, unknown>) => drive<Session>("supervisor", body);

/* The rows of one Inbox section, chat rows and the queue's own, in the order shown. */
const sectionRows = (p: Page, section: "inbox-waiting" | "inbox-team") =>
  p.getByTestId(section).locator('[data-testid="chat-row"], [data-testid="inbox-row"]');

/* The Inbox's filter buttons by their key (InboxQueue's FILTERS). */
const filter = (p: Page, key: string) => p.getByTestId("inbox-filter").locator(`button[data-filter="${key}"]`);

/* A mix for the member's Inbox, from each kind of sender (UC-26, UC-29): a mention by the owner (a person),
   the owner's request to take a plan (a person, waiting), a question from the owner's supervisor (another
   agent, waiting), the member's own supervisor's update to them, and planner-bot's work request (another
   agent, waiting). The person's waiting request is the oldest, so "people first" is not just "oldest first"
   reversed: the agents' rows are newer. */
async function seedInbox(): Promise<{ conv: string; words: Record<string, string> }> {
  const conv = await room();
  const words = { mention: `is the tokenizer landing ${tag()}`, take: `Take the billing plan ${tag()}`,
                  question: `may I read your staging index ${tag()}`, own: `the layout is drafted ${tag()}`,
                  agent: `Add a dry-run flag ${tag()}` };
  await drive("ask-teammate", { conv, title: words.take });
  await drive("post", { who: "owner", conv, text: `@member ${words.mention}`, to: ["member"] });
  const theirs = await supervisor({ who: "owner", conv, tag: "bench", goal: "Bench the reader" });
  await drive("post", { who: "owner", conv, session: theirs.session, kind: "question", expects_answer: true,
                        text: `@member a question: ${words.question}?`, to: ["member"] });
  const mine = await supervisor({ who: "member", conv, tag: "layout", goal: "Lay out the search page" });
  await drive("post", { who: "member", conv, session: mine.session, kind: "update", text: `@member ${words.own}`, to: ["member"] });
  await drive("agent", { conv, title: words.agent });
  const p = await toInbox("member");
  for (const w of Object.values(words)) await expect(p.getByTestId("inbox-queue")).toContainText(w);
  return { conv, words };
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

step(1, "UC-28 [inbox] the owner's direct message is one line in the member's Inbox until Show; Show opens it in place, a second click folds it, Open goes to the conversation", async () => {
  const words = `I told your index supervisor ${tag()}`;
  const dm = await directMessage(words);
  const member = await toInbox("member");
  const row = directRow(member, dm);
  await expect(row).toContainText(words);
  await expect(row.locator('[data-field="body"]')).toHaveCount(0);
  await row.getByTestId("chat-row-show").click();
  await expect(row.locator('[data-field="body"]')).toContainText(words);
  await expect(row.getByTestId("chat-row-show")).toHaveAttribute("aria-expanded", "true");
  await row.getByTestId("chat-row-show").click();
  await expect(row.locator('[data-field="body"]')).toHaveCount(0);
  await row.getByTestId("row-go").click();
  await expect(member.getByRole("list", { name: "Direct messages" }).locator(`button[data-conv="${dm}"]`)).toHaveAttribute("aria-current", "page");
  await expect(messageRow(member, words)).toHaveCount(1);
});

step(1, "UC-27 [inbox] the owner's direct messages are one row in the member's Inbox: a second message keeps one row, now with the newest message and a count of two", async () => {
  const first = `I told your index supervisor ${tag()}`;
  const dm = await directMessage(first);
  const member = await toInbox("member");
  const row = directRow(member, dm);
  await expect(row).toContainText(first);
  const second = `about the version byte ${tag()}`;
  await type(page("owner").getByTestId("composer"), second);
  await expect(messageRow(page("owner"), second)).toHaveCount(1);
  await expect(row).toHaveCount(1);
  await expect(row).toContainText(second);
  await expect(row.locator('[data-field="count"]')).toContainText("2");
});

step(1, "UC-29 [inbox, sidebar] the headings' counts agree with the sidebar's Inbox number (what waits on the member, and the team's new messages, a mention raising it); people's rows first; the first-use hint is dismissed for good", async () => {
  await seedInbox();
  const member = page("member");
  // Each heading's count is the rows under it; together they are the sidebar's number.
  const n = Number(await member.getByTestId("waiting-count").textContent());
  expect(n).toBeGreaterThanOrEqual(3);
  await expect(sectionRows(member, "inbox-waiting")).toHaveCount(n);
  const news = member.getByTestId("inbox-team").locator('[data-testid="chat-row"][data-state="unread"]');
  const fresh = await news.count();
  expect(fresh).toBeGreaterThanOrEqual(2);
  await expect(member.getByTestId("team-count")).toContainText(String(fresh));
  await expect(sidebar(member).getByTestId("inbox-badge")).toHaveText(String(n + fresh));

  // Within Waiting on you, every row from a person comes before every other.
  const from = await sectionRows(member, "inbox-waiting").evaluateAll((els) => els.map((e) => (e as HTMLElement).dataset.from ?? ""));
  const lastPerson = from.lastIndexOf("person");
  const firstOther = from.findIndex((f) => f !== "person");
  expect(lastPerson).toBeGreaterThanOrEqual(0);
  expect(firstOther).toBeGreaterThanOrEqual(0);
  expect(lastPerson).toBeLessThan(firstOther);

  // The first-use hint: there until Got it, and gone once the app is opened again.
  const hint = member.getByTestId("chat-hint");
  await expect(hint).toBeVisible();
  await hint.getByRole("button").click();
  await expect(hint).toHaveCount(0);
  await reopen("member");
  await expect(member.getByTestId("chat-hint")).toHaveCount(0);
});

step(1, "UC-26 [inbox] the filter row by who an item is from counts each kind; each filter shows only its rows, and All shows them all again", async () => {
  await seedInbox();
  const member = page("member");
  const all = member.getByTestId("inbox-queue").locator('[data-testid="chat-row"], [data-testid="inbox-row"]');
  const total = await all.count();
  await expect(filter(member, "all").getByTestId("filter-count")).toHaveText(String(total));
  const kinds: Record<string, string[]> = { people: ["person"], yours: ["own_supervisor"], agents: ["agent", "brindle"] };
  for (const [key, froms] of Object.entries(kinds)) {
    const n = Number(await filter(member, key).getByTestId("filter-count").textContent());
    expect(n, `the ${key} filter counts at least one row`).toBeGreaterThan(0);
    await filter(member, key).click();
    await expect(filter(member, key)).toHaveAttribute("aria-pressed", "true");
    await expect(all).toHaveCount(n);
    const shown = await all.evaluateAll((els) => els.map((e) => (e as HTMLElement).dataset.from ?? ""));
    for (const f of shown) expect(froms, `a row from ${f} under ${key}`).toContain(f);
  }
  await filter(member, "all").click();
  await expect(all).toHaveCount(total);
});

step(1, "UC-83 [inbox] the member's chosen filter is kept after a reload, and the owner's Inbox keeps its own", async () => {
  await seedInbox();
  // The owner has a chat row of their own: the member's mention.
  const { conv } = await drive<{ conv: string }>("room", { name: `is-${tag()}` });
  const said = `a note for the owner ${tag()}`;
  await drive("post", { who: "member", conv, text: `@owner ${said}`, to: ["owner"] });
  const owner = await toInbox("owner");
  await expect(chatRow(owner, "chat_mention", said)).toHaveCount(1);
  await expect(filter(owner, "all")).toHaveAttribute("aria-pressed", "true");

  const member = page("member");
  await filter(member, "yours").click();
  await reopen("member");
  await expect(filter(member, "yours")).toHaveAttribute("aria-pressed", "true");
  const shown = await member.getByTestId("inbox-queue").locator('[data-testid="chat-row"]').evaluateAll((els) => els.map((e) => (e as HTMLElement).dataset.from));
  expect(shown.length).toBeGreaterThan(0);
  for (const f of shown) expect(f).toBe("own_supervisor");

  // The owner's screen is theirs: still All.
  await reopen("owner");
  await expect(filter(owner, "all")).toHaveAttribute("aria-pressed", "true");
  await filter(member, "all").click();
});

/* ---- Part 2: mentions and the picker ---- */

step(2, "UC-20 [picker] typing @member. opens the picker on the member's supervisors with what a mention of one does; picking one tells it, in the member's Inbox", async () => {
  const conv = await room();
  const layout = await supervisor({ who: "member", conv, tag: "layout", goal: "Lay out the search page" });
  const bench = await supervisor({ who: "member", conv, tag: "bench", goal: "Bench the reader" });
  const owner = await toConv("owner", conv);
  const box = owner.getByTestId("composer").locator("textarea");
  await box.click();
  await box.pressSequentially("@member.");
  const list = owner.getByTestId("mention-list");
  await expect(sessionOption(list, layout)).toHaveCount(1);
  await expect(sessionOption(list, bench)).toHaveCount(1);
  // Only the member's supervisors: no person, no one else's session.
  const kinds = await list.locator('[role="option"]').evaluateAll((els) => els.map((e) => (e as HTMLElement).dataset.mention));
  for (const k of kinds) expect(k).toBe("supervisor");
  // The Read / Tell / Direct explanation: a teammate's supervisor takes the message as information. Checked
  // softly, so the rest of the step (picking one tells it) still runs.
  await expect.soft(list.locator(':not([role="option"])').filter({ hasText: /information/i })).not.toHaveCount(0);

  await sessionOption(list, layout).click();
  const words = `segment files carry a version byte ${tag()}`;
  await box.pressSequentially(words);
  await box.press("Enter");
  await expect(messageRow(owner, words)).toContainText(`@${layout.handle}.${layout.tag}`);

  // The member's screen: the session was told, in their Inbox.
  const member = await toInbox("member");
  await expect(chatRow(member, "chat_told", words)).toHaveCount(1);
});

step(2, "UC-21 [picker] typing @member lay narrows the picker to the member's session whose goal has a word starting lay", async () => {
  const conv = await room();
  const layout = await supervisor({ who: "member", conv, tag: "layout", goal: "Lay out the search page" });
  const bench = await supervisor({ who: "member", conv, tag: "bench", goal: "Bench the reader" });
  const owner = await toConv("owner", conv);
  const box = owner.getByTestId("composer").locator("textarea");
  await box.click();
  await box.pressSequentially("@member ");
  const list = owner.getByTestId("mention-list");
  await expect(sessionOption(list, layout)).toHaveCount(1);
  await expect(sessionOption(list, bench)).toHaveCount(1);
  await box.pressSequentially("lay");
  await expect(sessionOption(list, layout)).toHaveCount(1);
  await expect(sessionOption(list, bench)).toHaveCount(0);
  // A word no goal has: no session of the member's is offered.
  await box.pressSequentially("zz");
  await expect(list.locator('[role="option"][data-mention="supervisor"]')).toHaveCount(0);
  await box.fill("");
});

step(2, "UC-22 [channel] mentioning the member in a private channel they are not in notifies no one; the line under the owner's message offers to add them, saying they will see its history; adding them notifies them of it", async () => {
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

  // Add them: the member has the channel, and the mention in their Inbox.
  await line.getByTestId("notice-add").click();
  await expect(line).toHaveAttribute("data-state", "added");
  await expect(sidebarRow("member", conv)).toHaveCount(1);
  await expect(chatRow(member, "chat_mention", words)).toHaveCount(1);
});

step(2, "UC-22 [channel] mentioning a supervisor whose owner is not in the channel offers to add its owner, the member, who is then told of the message", async () => {
  const home = await room();
  const layout = await supervisor({ who: "member", conv: home, tag: "layout", goal: "Lay out the search page" });
  // A channel that links the same repository, without the member.
  const conv = await room({ members: [], link: true });
  const owner = await toConv("owner", conv);
  const words = `the reader expects v2 ${tag()}`;
  const box = owner.getByTestId("composer").locator("textarea");
  await box.click();
  // The member's supervisor by its handle, typed out: the picker offers only sessions offered in this channel,
  // and the member (not in it) offers none here.
  await box.pressSequentially(`@member.${layout.tag} ${words}`);
  await box.press("Escape");
  await box.press("Enter");
  const line = owner.getByRole("log", { name: "Messages" }).locator('li[data-notice="owner_not_member"]');
  await expect(line).toHaveCount(1);
  await line.getByTestId("notice-add").click();
  await expect(line).toHaveAttribute("data-state", "added");
  await expect(sidebarRow("member", conv)).toHaveCount(1);
  const member = await toInbox("member");
  await expect(member.getByTestId("inbox-queue")).toContainText(words);
});

step(2, "UC-23 [inbox] the member tells one of the owner's sessions something; the owner's Inbox card offers to pass it on, as information by default or as an instruction, and the channel says which", async () => {
  const conv = await room();
  // A session on the owner's machine: the card passes a note only to a session it can tell there.
  const index = await drive<{ tag: string }>("told-session", { conv, prompt: "Rewrite the segment index" });
  const member = await toConv("member", conv);
  const words = `can the rewrite keep the old doc ids ${tag()}`;
  const box = member.getByTestId("composer").locator("textarea");
  await box.click();
  await box.pressSequentially(`@owner.${index.tag}`);
  await sessionOption(member.getByTestId("mention-list"), index).click();
  await box.pressSequentially(words);
  await box.press("Enter");
  await expect(messageRow(member, words)).toHaveCount(1);

  // The owner's Inbox: the told card, with a choice of how to pass it on, information by default.
  const owner = await toInbox("owner");
  const card = chatRow(owner, "chat_told", words);
  await expect(card).toHaveCount(1);
  await card.getByTestId("chat-row-show").click();
  const how = card.getByRole("combobox");
  await expect(how).toHaveValue("information");
  await how.selectOption("instruction");
  await expect(how).toHaveValue("instruction");
  // Picking the session passes the note to it.
  await card.getByTestId("pass-on").getByRole("button", { name: index.tag, exact: true }).click();
  await expect(card.getByTestId("pass-on")).toHaveAttribute("data-state", "passed");
  // The channel, on the member's screen, says it was passed on and how.
  await expect(messageRow(member, words).locator('[data-passed="instruction"]')).toHaveCount(1);
});

/* ---- Part 3: supervisors in the channel ---- */

step(3, "UC-39 [channel] the owner's supervisor's update reads in the member's channel as the supervisor's: an update, under its chip with its tag and its owner; the owner's channel shows the same", async () => {
  const conv = await room();
  const index = await supervisor({ who: "owner", conv, tag: "index", goal: "Rewrite the segment index" });
  const update = `every segment swap publishes a generation number ${tag()}`;
  await drive("post", { who: "owner", conv, session: index.session, kind: "update", text: update });
  for (const who of ["member", "owner"] as const) {
    const row = messageRow(await toConv(who, conv), update);
    await expect(row).toHaveAttribute("data-kind", "update");
    await expect(row.getByTestId("supervisor-chip")).toContainText(index.tag);
  }
});

/* UC-40's step, in part 5 after the steps that need the owner's Claude Code session still held. */
async function questionInThread(): Promise<void> {
  // The supervisor: the owner's Claude Code session, past its held command. What reaches it is its lead's
  // mail on the owner's daemon (as information, from the member): each item's full text is kept (held) for
  // read_messages, and its one line is delivered to the terminal.
  const { conv, agent } = await migration();
  await drive("allow", { agent });
  const fromMember = async () => (await drive<{ mail: { sender: string; held: boolean }[] }>("mail", { agent })).mail
    .filter((m) => m.held && m.sender === `remote:person:${handles.member}`).length;
  const before = await fromMember();
  const update = `every segment swap publishes a generation number ${tag()}`;
  const { seq } = await drive<{ seq: number }>("post", { who: "owner", conv, session: agent, kind: "update", text: update });
  const member = await toConv("member", conv);
  const row = messageRow(member, update);
  await expect(row).toHaveCount(1);

  // Its question in the update's thread, to the member.
  const question = `does the reader drop older generations ${tag()}`;
  await drive("post", { who: "owner", conv, session: agent, kind: "question", expects_answer: true, root: seq,
                        text: `@${handles.member} a question: ${question}?`, to: ["member"] });
  await expect(row.getByTestId("reply-box")).toHaveAttribute("data-count", "1");

  // The member's Inbox: waiting on them; Open goes to the thread.
  await toInbox("member");
  const card = chatRow(member, "chat_question", question);
  await expect(card).toHaveAttribute("data-state", "waiting");
  await expect(member.getByTestId("inbox-waiting").locator('[data-testid="chat-row"]').filter({ hasText: question })).toHaveCount(1);
  await card.getByTestId("row-go").click();
  const thread = member.getByTestId("thread-panel");
  await expect(thread.getByRole("log", { name: "Replies" })).toContainText(question);
  const answer = `yes, on each lookup ${tag()}`;
  await type(thread.getByTestId("thread-composer"), answer);
  await expect(thread.getByRole("log", { name: "Replies" })).toContainText(answer);
  await member.getByRole("button", { name: "Close thread" }).click();

  // The supervisor that asked is told: one more item of mail for it, from the member.
  await expect.poll(fromMember).toBe(before + 1);
  await expect.poll(async () => toldAndAnswered((await drive<{ text: string }>("pane", { agent })).text, "answered your question")).toBe(true);
  // The owner's side: the answer in the thread.
  const owner = await toConv("owner", conv);
  await messageRow(owner, update).getByTestId("reply-box").click();
  await expect(owner.getByTestId("thread-panel").getByRole("log", { name: "Replies" })).toContainText(answer);
  await owner.getByRole("button", { name: "Close thread" }).click();

  // Answered: the member's question no longer waits on them.
  await toInbox("member");
  await expect(member.getByTestId("inbox-waiting").locator('[data-testid="chat-row"]').filter({ hasText: question })).toHaveCount(0);
}

step(3, "UC-18 [ask] Check status on the owner's session answers from its records (state, milestone, last turn) and sends nothing to it", async () => {
  const conv = await room();
  const cache = await supervisor({ who: "owner", conv, milestone: "cache warmed" });
  const member = await toConv("member", conv);
  await member.getByTestId("active-work-toggle").click();
  const work = member.locator(`[data-testid="work-row"][data-session="${cache.session}"]`);
  await expect(work).toHaveAttribute("data-state", "working");
  await work.getByTestId("work-status").click();
  const sheet = member.getByTestId("status-sheet");
  await expect(sheet.getByTestId("status-records").locator('[data-field="milestone"]')).toHaveText("cache warmed");
  await expect(sheet.getByTestId("status-last")).toHaveAttribute("data-state", "loaded");
  await expect(sheet.getByTestId("status-last")).toContainText("Warming the cache.");
  await sheet.getByRole("button", { name: "Done" }).click();
  await member.getByRole("button", { name: "Close Active work" }).click();

  // Nothing reached the session or its owner: the channel is as empty on the owner's screen as before.
  const owner = await toConv("owner", conv);
  await expect(owner.getByRole("log", { name: "Messages" }).getByTestId("message-row")).toHaveCount(0);
});

step(3, "UC-19 [tell] Tell on the owner's session from Active work posts in the channel to the session; the owner's screen shows it told, and their Inbox has it", async () => {
  const conv = await room();
  const cache = await supervisor({ who: "owner", conv });
  const member = await toConv("member", conv);
  await member.getByTestId("active-work-toggle").click();
  const work = member.locator(`[data-testid="work-row"][data-session="${cache.session}"]`);
  await work.getByTestId("work-tell").click();
  const sheet = member.getByTestId("tell-sheet");
  const note = `the index moved to v2 ${tag()}`;
  await sheet.getByRole("textbox").fill(note);
  await sheet.getByTestId("tell-send").click();
  await expect(sheet).toHaveCount(0);
  await member.getByRole("button", { name: "Close Active work" }).click();

  const owner = await toConv("owner", conv);
  const told = messageRow(owner, note);
  await expect(told).toContainText(`@${cache.handle}.${cache.tag}`);
  await expect(told).toHaveAttribute("data-kind", "tell");
  await toInbox("owner");
  await expect(chatRow(owner, "chat_told", note)).toHaveCount(1);
});

/* A session whose second turn is brindle's own behind the scenes (a worker's report to it), which no
   one reading the transcript sees. */
const BEHIND = (said: string) => [
  { type: "turn_start", content: "Cache the search index" },
  { type: "assistant", content: said, stop_reason: "end_turn" },
  { type: "turn_end", reason: "done", steps: 0 },
  { type: "turn_start", content: "brindle delivered this message from developer agent a1b2c3:\nthe reviewer's notes are in", sender: "developer agent a1b2c3" },
  { type: "assistant", content: "Ok.", stop_reason: "end_turn" },
  { type: "turn_end", reason: "done", steps: 0 },
];

step(3, "UC-32 [transcript] the session's row in Active work opens its transcript read-only: the owner's turn, none of brindle's behind-the-scenes messages, no way to message it", async () => {
  const conv = await room();
  const said = `Warming the cache in two passes ${tag()}`;
  const cache = await supervisor({ who: "owner", conv, events: BEHIND(said) });
  const member = await toConv("member", conv);
  await member.getByTestId("active-work-toggle").click();
  await member.locator(`[data-testid="work-row"][data-session="${cache.session}"]`).getByTestId("work-open").click();
  const view = member.getByTestId("read-only-surface");
  await expect(view).toHaveAttribute("data-state", "loaded");
  await expect(view).toContainText(said);
  await expect(view).not.toContainText("the reviewer's notes are in");
  await expect(view.getByRole("textbox")).toHaveCount(0);
});

step(3, "UC-32 [transcript, channel] clicking a supervisor's name on its message opens its transcript", async () => {
  const conv = await room();
  const said = `Warming the cache in two passes ${tag()}`;
  const cache = await supervisor({ who: "owner", conv, events: BEHIND(said) });
  const update = `the cache is warm ${tag()}`;
  await drive("post", { who: "owner", conv, session: cache.session, kind: "update", text: update });
  const member = await toConv("member", conv);
  await messageRow(member, update).getByTestId("supervisor-chip").click();
  const view = member.getByTestId("read-only-surface");
  await expect(view).toHaveAttribute("data-state", "loaded");
  await expect(view).toContainText(said);
});

/* ---- Part 5: the session views and permission requests ---- */

step(5, "UC-65 [session] the member's note to the owner's native session is a Told by card in its drawn view, still in view once its turn folds, and the folded line says what it did after the note", async () => {
  const conv = await room();
  const cache = await supervisor({ who: "owner", conv });
  // The member tells it from Active work.
  const member = await toConv("member", conv);
  await member.getByTestId("active-work-toggle").click();
  await member.locator(`[data-testid="work-row"][data-session="${cache.session}"]`).getByTestId("work-tell").click();
  const note = `segment files now carry a version byte ${tag()}`;
  await member.getByTestId("tell-sheet").getByRole("textbox").fill(note);
  await member.getByTestId("tell-sheet").getByTestId("tell-send").click();
  await member.getByRole("button", { name: "Close Active work" }).click();
  await expect(messageRow(member, note)).toHaveCount(1);
  // Delivered to the native lead as a teammate's mail (s2): its turn, as its log records it, then a turn of
  // the owner's after it.
  await drive("log", { who: "owner", session: cache.session, first: 4, events: [
    { type: "turn_start", content: `[team chat #${conv.slice(0, 6)}]\n${note}`, sender: `remote:person:${handles.member}` },
    { type: "tool_call", id: "c1", name: "Edit", arguments: { file_path: "tests/fixtures/reader.py", old_string: "v1", new_string: "v2" } },
    { type: "tool_result", tool_call_id: "c1", name: "Edit", content: "edited", is_error: false },
    { type: "assistant", content: "Updated the reader fixture for v2.", stop_reason: "end_turn" },
    { type: "turn_end", reason: "done", steps: 1 },
    { type: "turn_start", content: "Carry on with the cache." },
    { type: "assistant", content: "Carrying on.", stop_reason: "end_turn" },
    { type: "turn_end", reason: "done", steps: 0 },
  ] });

  // The owner opens their session's drawn view from Active work.
  const owner = await toConv("owner", conv);
  await owner.getByTestId("active-work-toggle").click();
  await owner.locator(`[data-testid="work-row"][data-session="${cache.session}"]`).getByTestId("work-open").click();
  const view = owner.getByTestId("read-only-surface");
  await expect(view).toHaveAttribute("data-state", "loaded");
  const told = view.getByTestId("told");
  await expect(told).toContainText("@member");
  await expect(told).toContainText(note);
  await expect(told).toBeVisible();
  await expect(view.getByTestId("folded-work").getByTestId("after-note")).toContainText("@member");
});

/* A Claude Code session of the owner's, on their machine, in a checkout the channel links: its Claude Code is
   the scripted stand-in (journeys.json's scripted_claude, tests/fixtures/scripted_claude/inbox-supervisors.json),
   which asks to run HELD, held by brindle's hook for the owner's answer, then waits for teammates' notes.
   One for the part (the driver's /migration), started by the first step that needs it. */
// A push to a remote's default branch: what the owner's preset (autonomous) still asks about. The remote,
// staging, is a local bare copy (the driver's /migration): letting it run pushes nowhere real.
const HELD = "git push staging HEAD:main";
/* Whether `note` is a delivered line of the pane, tagged with the member, and the session answered it in the
   turn it started (the script's "Noted." after each delivered note). */
function toldAndAnswered(pane: string, note: string): boolean {
  const lines = pane.split("\n");
  const at = lines.findIndex((l) => l.includes(note));
  return at >= 0 && lines.filter((l) => l.includes(note)).length === 1 && lines[at].includes(`@${handles.member}`)
    && lines.slice(at + 1).some((l) => l.includes("Noted."));
}
let migrating: { conv: string; agent: string } | null = null;
async function migration(): Promise<{ conv: string; agent: string }> {
  migrating = await drive<{ conv: string; agent: string }>("migration", {});
  await expect(sidebarRow("owner", migrating.conv)).toHaveCount(1);
  await expect(sidebarRow("member", migrating.conv)).toHaveCount(1);
  return migrating;
}

// Its Inbox card: brindle asks to allow pushes into main.
const permissionCard = (p: Page) => p.getByTestId("permission-card").filter({ hasText: /pushes into main/ });

/* Open Active work on `p`'s open channel and press Refresh, as a person does (it loads when opened and on
   Refresh), until `agent`'s row is there and `check` holds for it; the row. */
async function workRow(p: Page, agent: string, check: (row: Locator) => Promise<void> = async () => undefined): Promise<Locator> {
  await p.getByTestId("active-work-toggle").click();
  const row = p.locator(`[data-testid="work-row"][data-session="${agent}"]`);
  await expect(async () => {
    await p.getByRole("button", { name: "Refresh", exact: true }).click();
    await expect(row).toHaveCount(1, { timeout: 3_000 });
    await check(row);
  }).toPass();
  return row;
}

step(5, "UC-24 [permission, inbox] a supervisor waiting on the owner's yes reads as waiting on them, not working, in the member's Active work; the request is in the owner's Inbox, waiting, and not in the member's", async () => {
  const { conv, agent } = await migration();
  const member = await toConv("member", conv);
  const waiting = async (row: Locator) => expect(row).toHaveAttribute("data-state", "waiting_owner", { timeout: 3_000 });
  await workRow(member, agent, waiting);
  await member.getByRole("button", { name: "Close Active work" }).click();
  const owner = await toInbox("owner");
  await expect(permissionCard(owner)).toHaveCount(1);
  await toInbox("member");
  await expect(permissionCard(member)).toHaveCount(0);
  await expect(member.locator('[data-kind="permission"]').filter({ hasText: HELD })).toHaveCount(0);
});

step(5, "UC-24 [permission, inbox] the owner's Inbox card for the request has Deny, Allow once and Allow; Later sets it aside still counted and answerable; Allow once lets the session go on", async () => {
  const { conv, agent } = await migration();
  const owner = await toInbox("owner");
  const card = permissionCard(owner);
  await expect(card).toHaveCount(1);
  // Allow (keep the approval) shows where the org's policy lets members keep one, as the driver set it.
  for (const name of ["Deny", "Allow once", "Allow"]) await expect(card.getByRole("button", { name, exact: true })).toHaveCount(1);
  const before = Number(await owner.getByTestId("waiting-count").textContent());
  // The quiet control that sets it aside.
  await card.getByRole("button", { name: "Later" }).click();
  // Away and back (in the app: a reload would drop the app's link to the daemon, which holds the request
  // only while an app is there to answer it): still counted, still there, still answerable.
  await toConv("owner", conv);
  await toInbox("owner");
  await expect(owner.getByTestId("waiting-count")).toHaveText(String(before));
  await expect(permissionCard(owner)).toHaveCount(1);
  // Set aside, the card offers Answer now, which brings the answers back.
  await permissionCard(owner).getByRole("button", { name: "Answer now" }).click();
  await permissionCard(owner).getByRole("button", { name: "Allow once", exact: true }).click();
  await expect(permissionCard(owner)).toHaveCount(0);
  await expect.poll(async () => (await drive<{ text: string }>("pane", { agent })).text).toContain("Pushed the migration to main.");
  // The member's Active work: no longer waiting on the owner.
  const member = await toConv("member", conv);
  const going = async (row: Locator) => expect(row).not.toHaveAttribute("data-state", "waiting_owner", { timeout: 3_000 });
  await workRow(member, agent, going);
  await member.getByRole("button", { name: "Close Active work" }).click();
});

step(5, "UC-66 [session] the member's note to the owner's Claude Code session arrives in its terminal as one delivered line tagged with the member", async () => {
  const { conv, agent } = await migration();
  // Past its held command (the step before answers it on screen; here only if that did not).
  await drive("allow", { agent });
  await expect.poll(async () => (await drive<{ text: string }>("pane", { agent })).text).toContain("Pushed the migration to main.");
  // The member tells it from Active work.
  const member = await toConv("member", conv);
  await (await workRow(member, agent)).getByTestId("work-tell").click();
  const note = `leave production alone ${tag()}`;
  await member.getByTestId("tell-sheet").getByRole("textbox").fill(note);
  await member.getByTestId("tell-sheet").getByTestId("tell-send").click();
  await member.getByRole("button", { name: "Close Active work" }).click();
  await expect(messageRow(member, note)).toHaveCount(1);
  // In its terminal: one line, the note, tagged with the member; the session took it as its next turn.
  await expect.poll(async () => toldAndAnswered((await drive<{ text: string }>("pane", { agent })).text, note)).toBe(true);
  // The owner's screen: the session itself opens, on its terminal, not a transcript of it. A browser tab
  // has no shell to attach to the tmux pane with, so the pane's place holds the app's card saying so.
  const owner = await toConv("owner", conv);
  await (await workRow(owner, agent)).getByTestId("work-open").click();
  await expect(owner.getByTestId("agent-id")).toHaveText(agent);
  await expect(owner.getByTestId("state-card")).toHaveAttribute("data-kind", "failed");
  // Only the card for a pane that can't be shown here offers this; a session that failed offers Restart.
  await expect(owner.getByTestId("state-card").getByRole("button", { name: "Check again" })).toBeVisible();
  await expect(owner.getByTestId("read-only-surface")).toHaveCount(0);
});

step(5, "UC-40 [thread, inbox] the owner's supervisor asks the member a question in its update's thread; it waits in the member's Inbox, Open goes to the thread, and the member's answer reaches that supervisor as information and shows in the owner's thread", questionInThread);

/* A session waiting on its owner's yes for a command: its log, as a native lead records the request. */
const ASKS = (command: string) => [
  { type: "turn_start", content: "Run the index migration" },
  { type: "tool_call", id: "m1", name: "Bash", arguments: { command } },
  { type: "permission_request", id: `p${Math.random().toString(36).slice(2, 10)}`, tool: "Bash", command, via: "app", keepable: true,
    tool_call_id: "m1", name: "Bash", arguments: { command } },
];

step(5, "UC-25 [transcript, permission] the member reading the waiting session's transcript sees the request, waiting on its owner, with no answer buttons", async () => {
  const conv = await room();
  const command = `python scripts/migrate_index.py --apply --target staging-${tag()}`;
  const migrate = await supervisor({ who: "owner", conv, tag: "migrate", goal: "Migrate the index", events: ASKS(command) });
  await drive("status", { session: migrate.session, change: { state: "waiting_owner" } });
  const member = await toConv("member", conv);
  await member.getByTestId("active-work-toggle").click();
  await member.locator(`[data-testid="work-row"][data-session="${migrate.session}"]`).getByTestId("work-open").click();
  const view = member.getByTestId("read-only-surface");
  await expect(view).toHaveAttribute("data-state", "loaded");
  const request = view.getByTestId("permission");
  await expect(request).toHaveAttribute("data-state", "waiting-owner");
  await expect(request).toContainText(command);
  await expect(request.getByRole("button")).toHaveCount(0);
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
  await row.getByTestId("chat-row-show").click();
  const card = row.getByTestId("work-request");
  await expect(card).toHaveAttribute("data-state", "submitted");
  await expect(card).toContainText("--dry-run");
  await expect(card.getByRole("button", { name: "Accept" })).toHaveCount(1);
  await expect(card.getByRole("button", { name: "Reject" })).toHaveCount(1);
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
  await card.getByRole("button", { name: "Reject" }).click();
  const form = card.getByTestId("request-reject");
  await expect(form).toBeVisible();
  const reason = `Not this sprint ${tag()}`;
  await form.getByRole("textbox").fill(reason);
  await form.getByRole("button", { name: "Reject" }).click();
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
  await expect(card.getByRole("button", { name: /^(Accept|Reject)$/ })).toHaveCount(0);
  await messageRow(member, title).getByRole("button", { name: "Open" }).click();
  await expect(member.getByTestId("work-request-page").getByTestId("request-exchange").locator('[data-exchange="deleted"]')).toHaveCount(1);
});

step(4, "UC-44 [a2a] the member's supervisor's clarifying question and planner-bot's answer show in the exchange list", async () => {
  const conv = await room();
  const title = `Upgrade the tokenizer ${tag()}`;
  const { request } = await drive<{ request: string }>("agent", { conv, title });
  const layout = await supervisor({ who: "member", conv, tag: "layout", goal: "Lay out the search page" });
  const question = `Which version: 2.4 or 3.0? ${tag()}`;
  await drive("request-act", { who: "member", request, action: "question", text: question, session: layout.session });
  const member = await toConv("member", conv);
  await messageRow(member, title).getByRole("button", { name: "Open" }).click();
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
  await messageRow(member, title).getByRole("button", { name: "Open" }).click();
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
  await messageRow(owner, title).getByRole("button", { name: "Open" }).click();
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
  await expect.poll(async () => (await drive<{ text: string }>("pane", { agent: started.agent })).text).toContain(title);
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

step(4, "UC-53 [channel] the owner's supervisor asks the member for work twice; the member rejects one with a reason the owner reads on its card and page, and the other still waits", async () => {
  const conv = await room();
  const index = await supervisor({ who: "owner", conv, tag: "index", goal: "Rewrite the segment index" });
  const first = `Check the generation on each lookup ${tag()}`;
  const one = await drive<{ request: string }>("supervisor-request", { who: "owner", conv, session: index.session, title: first, to: "member" });
  const second = `Drop entries from older generations ${tag()}`;
  const two = await drive<{ request: string }>("supervisor-request", { who: "owner", conv, session: index.session, title: second, to: "member" });

  // The member rejects the second with a reason; the owner's card reads it.
  const member = await toConv("member", conv);
  const theirs = requestCard(member, two.request);
  await theirs.getByRole("button", { name: "Reject" }).click();
  const reason = `I'm on the parser this sprint ${tag()}`;
  await theirs.getByTestId("request-reject").getByRole("textbox").fill(reason);
  await theirs.getByTestId("request-reject").getByRole("button", { name: "Reject" }).click();
  await expect(theirs).toHaveAttribute("data-state", "rejected");
  const owner = await toConv("owner", conv);
  await expect(requestCard(owner, two.request)).toHaveAttribute("data-state", "rejected");
  await messageRow(owner, second).getByRole("button", { name: "Open" }).click();
  await expect(owner.getByTestId("work-request-page").getByTestId("request-exchange")).toContainText(reason);
  // The first, not acted on, still waits for the member.
  await toConv("member", conv);
  await expect(requestCard(member, one.request)).toHaveAttribute("data-state", "submitted");
});

step(4, "UC-53 [channel] the owner deletes their supervisor's work request to the member from its card; the member's card shows it withdrawn", async () => {
  const conv = await room();
  const index = await supervisor({ who: "owner", conv, tag: "index", goal: "Rewrite the segment index" });
  const first = `Check the generation on each lookup ${tag()}`;
  const one = await drive<{ request: string }>("supervisor-request", { who: "owner", conv, session: index.session, title: first, to: "member" });
  const member = await toConv("member", conv);
  await expect(requestCard(member, one.request)).toHaveAttribute("data-state", "submitted");
  const owner = await toConv("owner", conv);
  const del = requestCard(owner, one.request).getByRole("button", { name: /delete/i });
  await expect(del).toHaveCount(1);
  await del.click();
  await expect(requestCard(member, one.request)).toHaveAttribute("data-state", "canceled");
});
