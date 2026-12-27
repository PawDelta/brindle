/* The Team chat journey in a real browser over real daemons (scripts/team_chat_browser_journey.py, which
   starts them; playwright.real.config.ts). Two people, the owner and the member, each with a browser
   context on the app served for their own daemon; every step is done on one person's screen and checked
   on the other's. Each step's title names its use cases and the mock-up's screens (docs/design/team-chat/
   spec.md, section 1). The steps run in order and share what they made: a step that fails skips the rest,
   and the script counts a skipped step as failed. */

import { expect, test, type Browser, type BrowserContext, type Locator, type Page } from "@playwright/test";

type Who = "owner" | "member";

const appUrl = (who: Who) => `http://127.0.0.1:${process.env[`E2E_${who.toUpperCase()}_PORT`]}`;

/* What no screen does (a session's status, a decision for the Library, an outside agent's request), done by
   the script through the routes its e2e driver uses. */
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
  // A fresh daemon asks first for a permission preset, and New session offers its walkthrough: the person
  // skips both, as anyone may. With no project yet New session has the first run's slim rail, so they go to
  // the Inbox, where the whole rail is, and open Chat from it.
  const skip = page.getByRole("button", { name: "Skip for now" });
  const inbox = page.getByRole("complementary", { name: "Sidebar" }).getByRole("button", { name: "Inbox" });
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
/* What the steps made, for the steps after them: the channel, its first message, the direct conversation. */
const made: { channel?: string; conv?: string; first?: string; dm?: string; searched?: string } = {};

/* Words of this run, so a step finds only what it sent. */
const tag = () => Math.random().toString(36).slice(2, 8);

const sidebarRow = (who: Who, conv: string): Locator => page(who).locator(`[data-testid="chat-groups"] button[data-conv="${conv}"]`);

/* Chat's lists, from the rail: the Inbox stands alone, with none beside it. */
async function toChat(p: Page) {
  const chat = p.locator('[data-place="chat"]');
  if ((await chat.getAttribute("aria-expanded")) !== "true") await chat.click();
}

/* The open conversation's message whose words are `text` (not a reply in a thread panel). */
const messageRow = (p: Page, text: string): Locator =>
  p.getByRole("log", { name: "Messages" }).getByTestId("message-row").filter({ hasText: text });

/* Write in a composer and send it with Enter, as a person does. */
async function type(composer: Locator, text: string) {
  const box = composer.locator("textarea");
  await box.fill(text);
  await box.press("Enter");
}

/* Send in the open conversation; it shows as sent on the sender's own screen. */
async function send(p: Page, text: string) {
  await type(p.getByTestId("composer"), text);
  await expect(messageRow(p, text)).toHaveCount(1);
}

/* Choose someone in a PrincipalPicker: search, pick, Add. */
async function choose(picker: Locator, sub: string, search: string) {
  await picker.getByRole("searchbox").fill(search);
  const list = picker.getByRole("combobox");
  await expect(list.locator(`option[value="person:${sub}"]`)).toHaveCount(1);
  await list.selectOption(`person:${sub}`);
  await picker.getByRole("button", { name: "Add" }).click();
}

/* The journey runs in two parts, each against a server and daemons of its own (E2E_PART, from the script):
   the server allows an address 120 signed-in calls a minute, and the whole journey at a machine's pace is
   more than one person's screens make in a minute. Unset, both parts run here. */
const PART = process.env.E2E_PART ?? "";
function step(part: 1 | 2, title: string, body: () => Promise<void>) {
  if (!PART || PART === String(part)) test(title, body);
}

test.describe.configure({ mode: "serial" });

test.beforeAll(async ({ browser }, info) => {
  made.channel = `journey-${info.project.name}-${Math.random().toString(36).slice(2, 6)}`;
  // The second part starts from what the first made on screen: the owner's private channel with the member.
  if (PART === "2") made.conv = (await drive<{ conv: string }>("channel", { name: made.channel })).conv;
  people.owner = await open(browser, "owner");
  people.member = await open(browser, "member");
  if (PART === "2") for (const who of ["owner", "member"] as const) await expect(sidebarRow(who, made.conv!)).toHaveCount(1);
});

test.afterAll(async () => {
  for (const who of ["owner", "member"] as const) await people[who]?.context.close();
});

step(1, "UC-11, UC-12 [sidebar, members] the owner creates a private channel and adds the member from Members; it shows in the member's sidebar", async () => {
  const owner = page("owner");
  // The sidebar's "+" beside Channels opens the Channels page, where New channel names one and picks who sees it.
  await owner.getByTestId("chat-groups").getByRole("button", { name: "Find or create a channel" }).click();
  const channels = owner.getByRole("region", { name: "Channels" });
  await channels.getByRole("button", { name: "New channel" }).click();
  await channels.getByRole("textbox", { name: "Name the new channel" }).fill(made.channel!);
  await channels.getByRole("button", { name: "Create private channel" }).click();
  const header = owner.getByTestId("channel-header");
  await expect(header).toContainText(made.channel!);
  made.conv = (await owner.locator('[data-testid="chat-groups"] button[aria-current="page"]').getAttribute("data-conv"))!;
  expect(made.conv).toBeTruthy();
  await expect(sidebarRow("member", made.conv!)).toHaveCount(0);

  // Members, in the channel's header: the member is added, and listed.
  await header.getByRole("button", { name: /members?$/i }).click();
  const sheet = owner.getByTestId("members");
  await choose(sheet.getByTestId("principal-picker"), "member", "member");
  await sheet.getByRole("button", { name: "Add 1 to the channel" }).click();
  // The people in it (the list also has brindle's own row, which is in every channel).
  await expect(sheet.getByRole("list", { name: "Members" }).locator('li[data-kind="person"]')).toHaveCount(2);

  // On the member's screen: the channel, under Channels.
  await expect(page("member").getByRole("list", { name: "Channels" }).locator(`button[data-conv="${made.conv}"]`)).toContainText(made.channel!);
  await sheet.getByRole("button", { name: "Close sheet" }).click();
});

step(1, "UC-13 [channel, thread] the owner's message reaches the member, whose reply in its thread reaches the owner's thread panel", async () => {
  const said = `the cache warms at nine ${tag()}`;
  await send(page("owner"), said);

  // The member opens the channel from the sidebar: the owner's message, once.
  const member = page("member");
  await sidebarRow("member", made.conv!).click();
  const row = messageRow(member, said);
  await expect(row).toHaveCount(1);
  made.first = said;

  // Reply, in the thread panel beside the channel.
  await row.hover();
  await row.getByRole("button", { name: "Reply" }).click();
  const thread = member.getByTestId("thread-panel");
  const reply = `nine works for me ${tag()}`;
  await type(thread.getByTestId("thread-composer"), reply);
  await expect(thread.getByRole("log", { name: "Replies" })).toContainText(reply);

  // The owner's screen: the message's reply box counts it, and opens the thread with the reply in it.
  const box = messageRow(page("owner"), said).getByTestId("reply-box");
  await expect(box).toHaveAttribute("data-count", "1");
  await box.click();
  await expect(page("owner").getByTestId("thread-panel").getByRole("log", { name: "Replies" })).toContainText(reply);
  await page("owner").getByRole("button", { name: "Close thread" }).click();
  await member.getByRole("button", { name: "Close thread" }).click();
});

step(1, "UC-35 [dm] the owner starts a direct conversation with the member; it is under the member's Direct messages with the message", async () => {
  const owner = page("owner");
  await owner.getByRole("button", { name: "New message" }).click();
  const form = owner.getByTestId("create-channel");
  await choose(form.getByTestId("principal-picker"), "member", "member");
  await form.getByRole("button", { name: "Start" }).click();
  // The new conversation opens once the server has made it (until then the channel is still in front).
  const opened = owner.getByRole("list", { name: "Direct messages" }).locator('button[aria-current="page"]');
  await expect(opened).toHaveCount(1);
  // A direct conversation is named for the other person.
  await expect(owner.getByRole("region", { name: /member/ })).toBeVisible();
  made.dm = (await opened.getAttribute("data-conv"))!;
  expect(made.dm).toBeTruthy();
  const said = `just between us ${tag()}`;
  await send(owner, said);

  // The member's Direct messages: the conversation, marked as for them, with the message in it.
  const member = page("member");
  const row = member.getByRole("list", { name: "Direct messages" }).locator(`button[data-conv="${made.dm}"]`);
  await expect(row).toHaveAttribute("data-mark", "direct");
  await row.click();
  await expect(messageRow(member, said)).toHaveCount(1);
  await expect(row).toHaveAttribute("data-mark", "none");
});

step(1, "UC-20, UC-28 [picker, sidebar] the owner @mentions the member from the picker; it stays out of the member's Inbox and Chat opens the message", async () => {
  const owner = page("owner");
  await sidebarRow("owner", made.conv!).click();
  const box = owner.getByTestId("composer").locator("textarea");
  await box.click();
  await box.pressSequentially("@memb");
  const picker = owner.getByTestId("mention-list");
  await picker.locator('[role="option"][data-key="member"]').click();
  const words = `can you check the warm-up ${tag()}`;
  await box.pressSequentially(words);
  await box.press("Enter");
  await expect(messageRow(owner, words)).toContainText("@member");

  // The mention has no Inbox row; the member reaches it through the channel in Chat.
  const member = page("member");
  await sidebarRow("member", made.conv!).click();
  await expect(member.locator(`[data-testid="chat-groups"] button[data-conv="${made.conv}"]`)).toHaveAttribute("aria-current", "page");
  await expect(messageRow(member, words)).toBeInViewport();
  await member.getByRole("complementary", { name: "Sidebar" }).getByRole("button", { name: "Inbox" }).click();
  await expect(member.locator('[data-testid="chat-row"][data-kind="chat_mention"]').filter({ hasText: words })).toHaveCount(0);
  await expect(member.getByTestId("inbox-queue")).not.toContainText(words);
});

step(1, "UC-60 [sidebar] the owner's new message marks the channel bold on the member's sidebar; opening it clears the mark", async () => {
  const member = page("member");
  await member.getByRole("complementary", { name: "Sidebar" }).getByRole("button", { name: "Inbox" }).click();
  const row = sidebarRow("member", made.conv!);
  await expect(row).toHaveAttribute("data-mark", "none");

  await sidebarRow("owner", made.conv!).click();
  const said = `the index is rebuilt ${tag()}`;
  await send(page("owner"), said);
  made.searched = said;

  await expect(row).toHaveAttribute("data-mark", "unread");
  await expect(row.getByTestId("conv-count")).toHaveCount(0);
  await toChat(member);
  await row.click();
  await expect(messageRow(member, said)).toHaveCount(1);
  await expect(row).toHaveAttribute("data-mark", "none");
});

step(1, "UC-15 [search] the member searches the channel from its header and finds the owner's message, and jumps to it", async () => {
  const member = page("member");
  const header = member.getByTestId("channel-header");
  const box = header.getByRole("searchbox", { name: "Search messages" });
  await box.fill(made.first!.split(" ").slice(0, 4).join(" "));
  const results = member.getByTestId("search-drop").getByRole("list", { name: "Results" });
  await expect(results).toHaveAttribute("data-state", "found");
  const hit = results.getByRole("button").filter({ hasText: made.first! });
  await expect(hit).toHaveCount(1);
  await hit.click();
  await expect(messageRow(member, made.first!)).toBeInViewport();
  await box.press("Escape");
});

step(2, "UC-16, UC-19 [channel] the channel offers neither Active work nor Tell, on either screen", async () => {
  for (const who of ["owner", "member"] as const) {
    await sidebarRow(who, made.conv!).click();
    await expect(page(who).getByTestId("channel-header")).toContainText(made.channel!);
    for (const gone of ["active-work-toggle", "work-tell", "supervisor-chip"]) await expect(page(who).getByTestId(gone)).toHaveCount(0);
  }
});

step(2, "UC-38, UC-36 [channel, library-link] the owner links a Library document into a message; the member's screen shows its card with the title", async () => {
  // A decision reaches the Library only for a repository a live channel links: the driver links it to this one.
  const doc = await drive<{ doc: string; title: string }>("decision", { topic: "cache plan", conv: made.conv });
  const owner = page("owner");
  // The owner comes to the channel from the Inbox: a channel reads the Library's documents when it opens.
  await owner.getByRole("complementary", { name: "Sidebar" }).getByRole("button", { name: "Inbox" }).click();
  for (const who of ["owner", "member"] as const) {
    await toChat(page(who));
    await sidebarRow(who, made.conv!).click();
  }
  await owner.getByRole("button", { name: "Add to message" }).click();
  await owner.getByRole("button", { name: "Link a Library document" }).click();
  const pick = owner.getByRole("combobox", { name: "Library document to link" });
  await expect(pick.locator(`option[value="${doc.doc}"]`)).toHaveCount(1);
  await pick.selectOption(doc.doc);
  await expect(owner.getByTestId("library-linked")).toHaveAttribute("data-doc", doc.doc);
  const composer = owner.getByTestId("composer");
  const draft = composer.getByRole("textbox");
  await expect(draft).toHaveValue("");
  await composer.getByTestId("chat-file-picker").setInputFiles({ name: "cache-notes.txt", mimeType: "text/plain", buffer: Buffer.from("Cache notes") });
  const removeFile = composer.getByRole("button", { name: "Remove cache-notes.txt" });
  const removeLink = composer.getByRole("button", { name: "Remove the Library link" });
  await expect(removeFile).toBeInViewport({ ratio: 1 });
  await expect(removeLink).toBeInViewport({ ratio: 1 });
  await draft.fill("Notes for the cache plan\n".repeat(40));
  await expect(removeFile).toBeInViewport({ ratio: 1 });
  await expect(removeLink).toBeInViewport({ ratio: 1 });
  await removeFile.click();
  const said = `the plan for the cache ${tag()}`;
  await send(owner, said);

  const card = messageRow(page("member"), said).getByTestId("chat-library-card");
  await expect(card).toHaveAttribute("data-doc", doc.doc);
  await expect(card).toContainText(doc.title);
});

step(2, "UC-31, UC-42 [inbox, a2a] an outside agent's work request reaches the member, who rejects it with a reason; the owner's screen shows it rejected", async () => {
  const title = `Add a changelog entry ${tag()}`;
  const { request } = await drive<{ request: string }>("work-request", { conv: made.conv, title });

  // The member's Inbox: the request's row; in the channel, its card with Accept and Decline.
  const member = page("member");
  await member.getByRole("complementary", { name: "Sidebar" }).getByRole("button", { name: "Inbox" }).click();
  await expect(member.locator('[data-testid="chat-row"][data-kind="chat_work_request"]').filter({ hasText: title })).toHaveCount(1);
  await toChat(member);
  await sidebarRow("member", made.conv!).click();
  const card = member.locator(`[data-testid="work-request"][data-request="${request}"]`);
  await expect(card).toHaveAttribute("data-state", "submitted");
  await card.getByRole("button", { name: "Decline" }).click();
  const reason = `Not this sprint ${tag()}`;
  await card.getByTestId("request-reject").getByRole("textbox").fill(reason);
  await card.getByTestId("request-reject").getByRole("button", { name: "Decline" }).click();
  await expect(card).toHaveAttribute("data-state", "rejected");

  // The owner's screen: the request's page, rejected, with the member's reason.
  const owner = page("owner");
  await messageRow(owner, title).getByRole("button", { name: "Open" }).click();
  const opened = owner.getByTestId("work-request-page").getByTestId("work-request");
  await expect(opened).toHaveAttribute("data-state", "rejected");
  await expect(opened.getByTestId("request-exchange")).toContainText(reason);
});

step(2, "UC-04, UC-12 [members, sidebar] the owner removes the member from Members; the channel leaves the member's screen", async () => {
  const owner = page("owner");
  await sidebarRow("owner", made.conv!).click();
  await owner.getByTestId("channel-header").getByRole("button", { name: /members?$/i }).click();
  const sheet = owner.getByTestId("members");
  const list = sheet.getByRole("list", { name: "Members" });
  // The people in it: the list also has brindle's own row, which nobody removes.
  const persons = list.locator('li[data-kind="person"]');
  const them = persons.filter({ has: owner.getByRole("button", { name: /^Remove / }) }).filter({ hasText: /member/ });
  await them.getByRole("button", { name: /^Remove / }).click();
  await expect(persons).toHaveCount(1);

  // The member's screen: no such channel in the sidebar, and its page no longer opens it.
  const member = page("member");
  await expect(sidebarRow("member", made.conv!)).toHaveCount(0);
  await expect(member.getByTestId("channel-view")).toHaveAttribute("data-state", "missing");
});
