/* The threads-attachments journey in a real browser over real daemons: the thread panel, search and its
   filters, direct messages, attachments; channels, their members and the house style. Its use cases are this
   journey's in journeys.json; run it with `scripts/team_chat_browser_journey.py --journey threads-attachments`.

   Each step is a test whose title, a string literal, is "<UC ids> [<mock-up screens>] <what is checked>"
   (as in team-chat.real.ts): the script finds the steps by their titles, statically, for the coverage check.
   A step that fails on a known finding ends its title with "(F-threads-attachments-<n>)", the finding's id
   in docs/design/team-chat/findings/threads-attachments.md (see findings/README.md).

   The steps come in groups, each a serial describe that makes what it needs (its own channel, through the
   driver where its screens are not what the group checks): a failed step skips only the rest of its group,
   and the next group starts on a fresh worker, so a group shares nothing with another. A step marked with
   a known finding is the last of its group.

   Two people, the owner (the organization's admin) and the member, each have a browser context on the app
   served for their own daemon; the seed's third person (`outsider`), who has no screen here, joins the
   organization through the driver, which also reads the server as them. */

import { readFile } from "node:fs/promises";
import { expect, test, type Browser, type BrowserContext, type Locator, type Page } from "@playwright/test";

type Who = "owner" | "member";

const appUrl = (who: Who) => `http://127.0.0.1:${process.env[`E2E_${who.toUpperCase()}_PORT`]}`;

/* What no screen does (the third person joining, a project on a machine, a supervisor's post), done by the
   script through the routes its e2e driver uses. */
async function drive<T>(action: string, body: Record<string, unknown>): Promise<T> {
  const got = await fetch(`${process.env.E2E_DRIVER}/${action}`, { method: "POST", body: JSON.stringify(body) });
  const answer = await got.json();
  if (!got.ok) throw new Error(`the driver's ${action}: ${answer.error ?? got.status}`);
  return answer as T;
}

/* A person's own daemon, asked directly with their token: what their machine answers where no screen is left
   to ask (a file of a channel they were taken out of). */
async function daemon(who: Who, path: string): Promise<number> {
  const got = await fetch(`${process.env[`E2E_${who.toUpperCase()}_DAEMON`]}/v1${path}`, {
    headers: { Authorization: `Bearer ${process.env[`E2E_${who.toUpperCase()}_TOKEN`]}` } });
  await got.arrayBuffer();
  return got.status;
}

const sidebar = (p: Page) => p.getByRole("complementary", { name: "Sidebar" });

/* The Inbox, where the whole sidebar is (a fresh daemon with no project shows the first run's slim rail). */
async function toInbox(p: Page) {
  await sidebar(p).getByRole("button", { name: "Inbox" }).click();
  await expect(p.getByTestId("chat-groups")).toBeVisible();
}

async function open(browser: Browser, who: Who): Promise<{ context: BrowserContext; page: Page }> {
  const base = appUrl(who);
  // A person who has already decided on the first-launch demo offer (Onboarding/Demo.tsx readDemoOffered).
  const context = await browser.newContext({ baseURL: base, acceptDownloads: true,
    storageState: { cookies: [], origins: [{ origin: base, localStorage: [{ name: "brindle.demo.offered", value: "1" }] }] } });
  const page = await context.newPage();
  await start(page);
  return { context, page };
}

/* The app from its start: a fresh daemon asks first for a permission preset, and New session offers its
   walkthrough; the person skips both, as anyone may, and goes to the Inbox. */
async function start(page: Page) {
  await page.goto("/");
  const skip = page.getByRole("button", { name: "Skip for now" });
  const inbox = sidebar(page).getByRole("button", { name: "Inbox" });
  const walkthrough = page.getByRole("dialog", { name: "Walkthrough" });
  await expect(inbox.or(skip).or(walkthrough).first()).toBeVisible();
  if (await skip.isVisible()) await skip.click();
  if (await walkthrough.isVisible()) await walkthrough.getByRole("button", { name: "Skip" }).click();
  await toInbox(page);
}

const people: Partial<Record<Who, { context: BrowserContext; page: Page }>> = {};
const page = (who: Who) => people[who]!.page;

/* Words of this run, so a step finds only what it sent. */
const tag = () => Math.random().toString(36).slice(2, 8);

const sidebarRow = (who: Who, conv: string): Locator => page(who).locator(`[data-testid="chat-groups"] button[data-conv="${conv}"]`);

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

/* Choose someone (`person:<sub>`) or a team (`team:<id>`) in a PrincipalPicker: search, pick, Add. */
async function choose(picker: Locator, value: string, search: string) {
  await picker.getByRole("searchbox").fill(search);
  const list = picker.getByRole("combobox");
  await expect(list.locator(`option[value="${value}"]`)).toHaveCount(1);
  await list.selectOption(value);
  await picker.getByRole("button", { name: "Add" }).click();
}

/* The conversation open on `who`'s screen: its id, from the sidebar's current row. */
async function current(who: Who): Promise<string> {
  const row = page(who).locator('[data-testid="chat-groups"] button[aria-current="page"]');
  await expect(row).toHaveCount(1);
  return (await row.getAttribute("data-conv"))!;
}

/* Members of the open conversation, from its header. */
async function members(p: Page): Promise<Locator> {
  await p.getByTestId("channel-header").getByRole("button", { name: "Members" }).click();
  const sheet = p.getByTestId("members");
  await expect(sheet.getByRole("list", { name: "Members" })).toBeVisible();
  return sheet;
}

/* A private channel of the owner's with the member in it, made through the owner's daemon (the driver's
   `channel`, as team-chat.real.ts's second part starts), once it is on both sidebars. */
async function channel(name: string): Promise<string> {
  const { conv } = await drive<{ conv: string }>("channel", { name: `${name}-${tag()}` });
  for (const who of ["owner", "member"] as const) await expect(sidebarRow(who, conv)).toHaveCount(1);
  return conv;
}

/* A thread on screen: the owner writes `root` in `conv`, the member replies in its panel, and the owner's
   reply then reaches the member's open panel. Leaves both panels open. */
async function thread(conv: string, root: string, first: string, reply: string) {
  const owner = page("owner"), member = page("member");
  await sidebarRow("owner", conv).click();
  await send(owner, root);
  await sidebarRow("member", conv).click();
  const row = messageRow(member, root);
  await row.hover();
  await row.getByRole("button", { name: "Reply" }).click();
  const panel = member.getByTestId("thread-panel");
  await type(panel.getByTestId("thread-composer"), first);
  await expect(panel.getByRole("log", { name: "Replies" })).toContainText(first);
  await messageRow(owner, root).getByTestId("reply-box").click();
  await type(owner.getByTestId("thread-panel").getByTestId("thread-composer"), reply);
  await expect(panel.getByRole("log", { name: "Replies" })).toContainText(reply);
}

/* A Threads you follow row on `p`'s Inbox, for the reply `text` (its excerpt). */
const followedRow = (p: Page, text: string): Locator =>
  p.getByRole("group", { name: "Threads you follow" }).locator('[data-testid="chat-row"][data-kind="chat_thread_reply"]').filter({ hasText: text });

/* `who` chooses what Team chat notifies them about, in Settings › Notifications (UC-33): `all` or the
   default, `mentions` ("Direct messages, mentions and @here"). Back to the Inbox after. */
async function level(who: Who, value: "all" | "mentions") {
  const p = page(who);
  await openSettings(p, "Notifications");
  const choice = p.getByRole("radiogroup", { name: "Notify me about" }).locator(`input[value="${value}"]`);
  // Checked once the daemon has saved it (the radio follows the saved level), so a click, then the wait.
  await choice.click();
  await expect(choice).toBeChecked();
  await expect(choice).toBeEnabled();
  await sidebar(p).getByRole("button", { name: "← Sessions" }).click();
  await toInbox(p);
}

/* Settings opens from the account button at the sidebar's foot; its rail takes the sidebar's place. */
async function openSettings(p: Page, tab: string) {
  await sidebar(p).getByRole("button", { name: "Open Account › Usage" }).click();
  await p.getByRole("tablist", { name: "Settings" }).getByRole("tab", { name: tab, exact: true }).click();
}

/* The machine reads the server's Inbox feed every 30 seconds (src/brindle/daemon/lifecycle.py
   SHARED_DOCS_EVERY); a row the server sends no person event for waits for that read, so a step that
   checks what the row does (not how soon it comes) waits that long. F-threads-attachments-1 checks how soon. */
const FEED_READ = { timeout: 45_000 };

/* A secret the daemon's masking takes out of a text file (tests/test_chat_library.py's). */
const SECRET = "ghp_" + "A1".repeat(18);

test.beforeAll(async ({ browser }) => {
  people.owner = await open(browser, "owner");
  people.member = await open(browser, "member");
  await drive("third", {});
});

/* A failed step keeps both people's screens, for its finding's evidence: <outputDir>/<step>/<who>.png. */
test.afterEach(async ({}, info) => {
  if (info.status === info.expectedStatus) return;
  for (const who of ["owner", "member"] as const) {
    const p = people[who]?.page;
    if (p && !p.isClosed()) await p.screenshot({ path: info.outputPath(`${who}.png`), fullPage: true }).catch(() => undefined);
  }
});

test.afterAll(async () => {
  for (const who of ["owner", "member"] as const) await people[who]?.context.close();
});

test.describe("channels and their members", () => {
  test.describe.configure({ mode: "serial" });
  let conv = "";

  test("UC-70 [sidebar] a project under an address no channel links brings a card suggesting a channel; Not now drops it for good; the channel exists only once the owner creates it, on both sidebars", async () => {
    const run = tag();
    const notes = `github.com/acme-notes-${run}/notes`, billing = `github.com/acme-billing-${run}/billing`;
    await drive("project", { who: "owner", name: `notes-${run}`, address: notes });
    await drive("project", { who: "owner", name: `billing-${run}`, address: billing });
    // The sidebar reads the machine's projects when the app starts: the owner opens it again.
    const owner = page("owner");
    await start(owner);
    const card = owner.getByTestId("suggested-channel");
    await expect(card).toHaveAttribute("data-address", notes);

    // Not now: that address is not suggested again, even after the app starts again; the next one is.
    await card.getByRole("button", { name: "Not now" }).click();
    await expect(card).toHaveAttribute("data-address", billing);
    await start(owner);
    await expect(card).toHaveAttribute("data-address", billing);

    // Nothing exists until someone accepts: no channel of the project's name on either screen.
    const name = `billing-${run}`;
    for (const who of ["owner", "member"] as const) {
      await expect(page(who).getByRole("list", { name: "Channels" }).getByText(name, { exact: true })).toHaveCount(0);
    }

    // Create: the project's name is filled in, and the project is linked once the channel exists.
    await card.getByRole("button", { name: `Create #${name}` }).click();
    const form = owner.getByTestId("create-channel");
    await expect(form.getByPlaceholder("e.g. search")).toHaveValue(name);
    await expect(form).toContainText(billing);
    await choose(form.getByTestId("principal-picker"), "person:member", "member");
    await form.getByRole("button", { name: "Create" }).click();
    await expect(owner.getByTestId("channel-header")).toContainText(`github.com/acme-billing-${run} · billing`);
    const made = await current("owner");
    await expect(card).toHaveCount(0);

    // The member's sidebar: the channel, and its header names the linked repository.
    const row = sidebarRow("member", made);
    await expect(row).toContainText(name);
    await row.click();
    await expect(page("member").getByTestId("channel-header")).toContainText(`github.com/acme-billing-${run} · billing`);
  });

  test("UC-11 [sidebar, members] the owner creates an open channel from the sidebar with the member named in the form; with no name it can't be created; it is open on the member's screen", async () => {
    const owner = page("owner");
    await owner.getByRole("button", { name: "Create a channel" }).click();
    const form = owner.getByTestId("create-channel");
    const create = form.getByRole("button", { name: "Create" });
    await expect(create).toBeDisabled();
    const typed = `Journey Threads ${tag()}`;
    await form.getByPlaceholder("e.g. search").fill(typed);
    // The name as the channel keeps it: lower case, words joined by dashes.
    const name = typed.toLowerCase().replace(/ /g, "-");
    await expect(form).toContainText(`#${name}`);
    await expect(form.getByRole("radio", { name: /^Open/ })).toBeChecked();
    await choose(form.getByTestId("principal-picker"), "person:member", "member");
    await create.click();
    const header = owner.getByTestId("channel-header");
    await expect(header).toContainText(name);
    await expect(header.locator('[data-visibility="private"]')).toHaveCount(0);
    conv = await current("owner");

    // The member, named in the form, has it under Channels, and it is open (not marked private).
    const member = page("member");
    const row = member.getByRole("list", { name: "Channels" }).locator(`button[data-conv="${conv}"]`);
    await expect(row).toContainText(name);
    await row.click();
    await expect(member.getByTestId("channel-header")).toContainText(name);
    await expect(member.getByTestId("channel-header").locator('[data-visibility="private"]')).toHaveCount(0);
  });

  test("UC-12 [members] the member, who did not create the channel, adds a team from Members; its person reads the channel's history, and the owner's Members lists them", async () => {
    const before = `said before anyone was added ${tag()}`;
    await sidebarRow("owner", conv).click();
    await send(page("owner"), before);
    const team = await drive<{ team: string; name: string }>("team", { name: `Journey search ${tag()}` });

    const member = page("member");
    await sidebarRow("member", conv).click();
    await expect(messageRow(member, before)).toHaveCount(1);
    const sheet = await members(member);
    await expect(sheet.getByRole("list", { name: "Members" }).locator("li")).toHaveCount(2);
    await choose(sheet.getByTestId("principal-picker"), `team:${team.team}`, team.name);
    await sheet.getByRole("button", { name: "Add 1 to the channel" }).click();
    await expect(sheet.getByRole("list", { name: "Members" })).toContainText("outsider");
    await sheet.getByRole("button", { name: "Close sheet" }).click();

    // The team's person, who has no screen here, reads the channel and what was said before they came.
    const read = await drive<{ status: number; texts: string[] }>("reads", { user: "outsider", conv });
    expect(read.status).toBe(200);
    expect(read.texts).toContain(before);

    // The owner's Members, opened afresh, lists them.
    const owned = await members(page("owner"));
    await expect(owned.getByRole("list", { name: "Members" })).toContainText("outsider");
    await owned.getByRole("button", { name: "Close sheet" }).click();
  });

  test("UC-10 [sidebar, channel] the owner links two repositories under one root from Members; both headers show the root address and the repositories; a long message reads in full on the member's screen", async () => {
    const run = tag();
    const root = `github.com/acme-search-${run}`;
    await drive("project", { who: "owner", name: `search-${run}`, address: `${root}/search` });
    await drive("project", { who: "owner", name: `search-ui-${run}`, address: `${root}/search-ui` });

    const owner = page("owner");
    await sidebarRow("owner", conv).click();
    const sheet = await members(owner);
    const links = sheet.getByRole("region", { name: "Linked repositories" });
    await links.getByRole("checkbox", { name: `search-${run}`, exact: true }).check();
    await links.getByRole("checkbox", { name: `search-ui-${run}`, exact: true }).check();
    await links.getByRole("button", { name: "Save links" }).click();
    await sheet.getByRole("button", { name: "Close sheet" }).click();

    const line = new RegExp(`^${root.replace(/\./g, "\\.")} · (search, search-ui|search-ui, search)$`);
    for (const who of ["owner", "member"] as const) {
      await sidebarRow(who, conv).click();
      await expect(page(who).getByTestId("channel-header").locator("p").filter({ hasText: root })).toHaveText(line);
    }

    // Every member reads every message in full: a long one arrives whole, with nothing folded away.
    const long = `the reindex plan ${run}: ` + Array.from({ length: 40 }, (_, i) => `step ${i + 1} moves one shard and checks it`).join(", ") + ".";
    await send(owner, long);
    const row = messageRow(page("member"), `the reindex plan ${run}`);
    await expect(row).toContainText(long);
    await expect(row.getByRole("button", { name: /show more|read more|expand/i })).toHaveCount(0);
  });
});

test.describe("threads and the Inbox", () => {
  test.describe.configure({ mode: "serial" });
  let conv = "", root = "", first = "";

  test("UC-13 [thread] a reply opens the thread in a panel beside the channel, empty at first; the member's reply and the owner's reach each other's open panels; there is no Threads page", async () => {
    conv = await channel("threads");
    const owner = page("owner"), member = page("member");
    root = `who owns cache invalidation ${tag()}`;
    await sidebarRow("owner", conv).click();
    await send(owner, root);
    await sidebarRow("member", conv).click();
    const row = messageRow(member, root);
    await expect(row).toHaveCount(1);

    // Reply: the panel opens beside the messages, with the message it answers and no replies yet.
    await row.hover();
    await row.getByRole("button", { name: "Reply" }).click();
    const panel = member.getByTestId("thread-panel");
    await expect(panel).toContainText(root);
    await expect(panel.locator('[data-state="empty"]')).toBeVisible();
    const log = await member.getByRole("log", { name: "Messages" }).boundingBox();
    const box = await panel.boundingBox();
    expect(box!.x).toBeGreaterThanOrEqual(log!.x + log!.width - 1);

    first = `the reader owns it ${tag()}`;
    await type(panel.getByTestId("thread-composer"), first);
    await expect(panel.getByRole("log", { name: "Replies" })).toContainText(first);

    // The owner: the reply box counts it and opens the thread; a second click keeps one panel.
    const replies = messageRow(owner, root).getByTestId("reply-box");
    await expect(replies).toHaveAttribute("data-count", "1");
    await replies.click();
    await replies.click();
    await expect(owner.getByTestId("thread-panel")).toHaveCount(1);
    await expect(owner.getByTestId("thread-panel").getByRole("log", { name: "Replies" })).toContainText(first);

    // The owner's reply reaches the member's open panel.
    const reply = `agreed, the reader ${tag()}`;
    await type(owner.getByTestId("thread-panel").getByTestId("thread-composer"), reply);
    await expect(panel.getByRole("log", { name: "Replies" })).toContainText(reply);

    // No Threads page: nothing in the sidebar opens one.
    await expect(sidebar(member).getByRole("button", { name: /^Threads/ })).toHaveCount(0);
    for (const p of [owner, member]) await p.getByRole("button", { name: "Close thread" }).click();
    await expect(member.getByTestId("thread-panel")).toHaveCount(0);
  });

  test("UC-14 [notifications, inbox, thread] with replies in followed threads chosen in Notifications, the thread's starter follows it: the member's reply is under the owner's Threads you follow, and Open opens the thread", async () => {
    const owner = page("owner");
    // The default level leaves these rows out (F-threads-attachments-3): both choose all new messages.
    await level("member", "all");
    await level("owner", "all");
    const row = followedRow(owner, first);
    await expect(row).toHaveCount(1, FEED_READ);
    await row.getByTestId("row-go").click();
    await expect(owner.getByTestId("thread-panel")).toContainText(root);
    await expect(owner.getByTestId("thread-panel").getByRole("log", { name: "Replies" })).toContainText(first);
    await owner.getByRole("button", { name: "Close thread" }).click();
  });

  test("UC-14 [inbox, thread] the member, who replied in the thread, finds the owner's next reply under Threads you follow; after Unfollow a further reply brings no row", async () => {
    const owner = page("owner"), member = page("member");
    await sidebarRow("owner", conv).click();
    await messageRow(owner, root).getByTestId("reply-box").click();
    const panel = owner.getByTestId("thread-panel");
    const next = `the index only signals ${tag()}`;
    await type(panel.getByTestId("thread-composer"), next);
    await expect(panel.getByRole("log", { name: "Replies" })).toContainText(next);

    await toInbox(member);
    const row = followedRow(member, next);
    await expect(row).toHaveCount(1, FEED_READ);
    // Open: the channel, with the thread beside it.
    await row.getByTestId("row-go").click();
    await expect(member.getByTestId("thread-panel").getByRole("log", { name: "Replies" })).toContainText(next);
    await member.getByRole("button", { name: "Close thread" }).click();

    // Unfollow, from the Inbox: the row says so.
    await toInbox(member);
    await row.getByTestId("row-unfollow").click();
    await expect(row.locator('[data-state="unfollowed"]')).toBeVisible();

    await owner.getByRole("button", { name: "Close thread" }).click();

    // A second thread the member follows (they reply in it), as the yardstick: a reply in the unfollowed
    // thread, then one in this one. Once the second is on the member's Inbox, the first had its chance:
    // it brings no row, and the server's row for that thread (if it keeps one) is not bumped to it.
    const other = `and the writer ${tag()}`;
    await send(owner, other);
    await sidebarRow("member", conv).click();
    await messageRow(member, other).hover();
    await messageRow(member, other).getByRole("button", { name: "Reply" }).click();
    await type(member.getByTestId("thread-panel").getByTestId("thread-composer"), `the writer too ${tag()}`);
    await member.getByRole("button", { name: "Close thread" }).click();
    await expect(messageRow(owner, other).getByTestId("reply-box")).toHaveAttribute("data-count", "1");

    const after = `one more for the record ${tag()}`;
    await messageRow(owner, root).getByTestId("reply-box").click();
    await type(panel.getByTestId("thread-composer"), after);
    await expect(panel.getByRole("log", { name: "Replies" })).toContainText(after);
    await owner.getByRole("button", { name: "Close thread" }).click();
    const still = `still on the writer ${tag()}`;
    await messageRow(owner, other).getByTestId("reply-box").click();
    await type(panel.getByTestId("thread-composer"), still);
    await expect(panel.getByRole("log", { name: "Replies" })).toContainText(still);
    await owner.getByRole("button", { name: "Close thread" }).click();

    await toInbox(member);
    await expect(followedRow(member, still)).toHaveCount(1, FEED_READ);
    await expect(followedRow(member, after)).toHaveCount(0);
    const key = `chat-thread:${conv}:${await messageRow(owner, root).getAttribute("data-seq")}`;
    const feed = await drive<{ items: { item_key: string; excerpt: string }[] }>("inbox", { user: "member" });
    expect(feed.items.filter((i) => i.item_key === key).map((i) => i.excerpt)).not.toContain(after);
  });

  test("UC-14 [inbox] a reply in a followed thread reaches the follower's machine as it happens (a person event of kind inbox, as a mention does), so it is on their Inbox at once (F-threads-attachments-1)", async () => {
    const owner = page("owner"), member = page("member");
    await sidebarRow("member", conv).click();
    await messageRow(member, root).getByTestId("reply-box").click();
    const said = `as it happens ${tag()}`;
    await type(member.getByTestId("thread-panel").getByTestId("thread-composer"), said);
    await member.getByRole("button", { name: "Close thread" }).click();
    const seq = (await messageRow(member, root).getAttribute("data-seq"))!;

    // The owner follows the thread (they started it): the server tells their machine at once (spec.md 5.9:
    // Inbox rows "arrive as person events of kind inbox").
    await expect.poll(async () => (await drive<{ inbox: string[] }>("person-events", { user: "owner" })).inbox)
      .toContain(`chat-thread:${conv}:${seq}`);
    await toInbox(owner);
    await expect(followedRow(owner, said)).toHaveCount(1, { timeout: 5_000 });
  });
});

test.describe("followed threads at the default level", () => {
  test.describe.configure({ mode: "serial" });

  test("UC-14 [inbox, thread] at the default level (direct messages, mentions and @here), a reply in a thread the owner started is under their Threads you follow, as the mock-up's Inbox shows (F-threads-attachments-3)", async () => {
    await level("owner", "mentions");
    const conv = await channel("default");
    const first = `the reader owns it ${tag()}`;
    await thread(conv, `who owns the warm-up ${tag()}`, first, `agreed ${tag()}`);
    for (const who of ["owner", "member"] as const) await page(who).getByRole("button", { name: "Close thread" }).click();
    await toInbox(page("owner"));
    await expect(followedRow(page("owner"), first)).toHaveCount(1, FEED_READ);
  });
});

test.describe("search", () => {
  test.describe.configure({ mode: "serial" });
  let conv = "", elsewhere = "", reply = "";

  test("UC-15 [search] the member searches everything they can read and jumps into a reply in a thread; a word nobody wrote finds nothing", async () => {
    conv = await channel("search");
    elsewhere = await channel("elsewhere");
    reply = `the cache key is the shard ${tag()}`;
    await thread(conv, `where does the cache key come from ${tag()}`, `from the router I think ${tag()}`, reply);
    const member = page("member");
    for (const p of [page("owner"), member]) await p.getByRole("button", { name: "Close thread" }).click();

    await sidebarRow("member", elsewhere).click();
    await member.getByTestId("channel-header").getByRole("button", { name: "Search" }).click();
    const bar = member.getByTestId("search-bar");
    const box = bar.getByRole("searchbox", { name: "Search messages" });
    const results = bar.getByRole("list", { name: "Results" });

    // Nothing found: said so.
    await box.fill(`zyxwvut${tag()}`);
    await expect(results).toHaveAttribute("data-state", "none");

    // In this conversation the reply is not found; in everything the member can read, it is, as in a thread.
    await box.fill(reply);
    await expect(results).toHaveAttribute("data-state", "none");
    await bar.getByRole("combobox", { name: "Where to search" }).selectOption("all");
    await expect(results).toHaveAttribute("data-state", "found");
    const hit = results.getByRole("button").filter({ hasText: reply });
    await expect(hit).toHaveCount(1);
    await expect(hit.locator('[data-in="thread"]')).toHaveCount(1);
    await hit.click();

    // Jump: the reply's channel, with its thread open and the reply in it.
    await expect(sidebarRow("member", conv)).toHaveAttribute("aria-current", "page");
    await expect(member.getByTestId("thread-panel").getByRole("log", { name: "Replies" })).toContainText(reply);
    await member.getByRole("button", { name: "Close thread" }).click();
  });

  test("UC-15 [search] the search bar has filters for channel, sender, date and thread beside its scope choice (F-threads-attachments-2)", async () => {
    const member = page("member");
    await sidebarRow("member", conv).click();
    const bar = member.getByTestId("search-bar");
    if (!(await bar.isVisible())) await member.getByTestId("channel-header").getByRole("button", { name: "Search" }).click();
    await expect(bar.getByRole("combobox", { name: "Where to search" })).toBeVisible();
    for (const filter of [/channel/i, /sender|from/i, /date|after|before|when/i, /thread/i]) {
      await expect(bar.getByLabel(filter).or(bar.getByRole("button", { name: filter })).first()).toBeVisible({ timeout: 5_000 });
    }
  });
});

test.describe("direct messages", () => {
  test.describe.configure({ mode: "serial" });

  test("UC-35 [dm] a direct conversation needs someone to start; adding the third person to it starts a group, under the member's Direct messages with its message, and the two-person conversation stays", async () => {
    const owner = page("owner"), member = page("member");
    await owner.getByRole("button", { name: "New message" }).click();
    const form = owner.getByTestId("create-channel");
    const start = form.getByRole("button", { name: "Start" });
    await expect(start).toBeDisabled();
    await choose(form.getByTestId("principal-picker"), "person:member", "member");
    await start.click();
    await expect(owner.getByRole("list", { name: "Direct messages" }).locator('button[aria-current="page"]')).toHaveCount(1);
    const dm = await current("owner");
    const pair = `between the two of us ${tag()}`;
    await send(owner, pair);

    // Members of the direct conversation: adding someone starts a group of all three, which opens.
    const sheet = await members(owner);
    await choose(sheet.getByTestId("principal-picker"), "person:outsider", "outsider");
    await sheet.getByRole("button", { name: "Start a group with them" }).click();
    await expect.poll(() => current("owner")).not.toBe(dm);
    const group = await current("owner");
    const said = `the three of us now ${tag()}`;
    await send(owner, said);

    // The member's Direct messages: the group with its message, and the two-person conversation as it was.
    const list = member.getByRole("list", { name: "Direct messages" });
    await list.locator(`button[data-conv="${group}"]`).click();
    await expect(messageRow(member, said)).toHaveCount(1);
    await expect(messageRow(member, pair)).toHaveCount(0);
    await list.locator(`button[data-conv="${dm}"]`).click();
    await expect(messageRow(member, pair)).toHaveCount(1);
    await expect(messageRow(member, said)).toHaveCount(0);

    // The third person reads the group, not the pair's conversation.
    expect((await drive<{ status: number; texts: string[] }>("reads", { user: "outsider", conv: group })).texts).toContain(said);
    expect((await drive<{ status: number }>("reads", { user: "outsider", conv: dm })).status).not.toBe(200);
  });

  test("UC-35 [dm] a direct conversation of the member's with the third person is not the owner's to read, though the owner is the organization's admin", async () => {
    const member = page("member");
    // From the Inbox, so the conversation that opens is the new one.
    await toInbox(member);
    await member.getByRole("button", { name: "New message" }).click();
    const form = member.getByTestId("create-channel");
    await choose(form.getByTestId("principal-picker"), "person:outsider", "outsider");
    await form.getByRole("button", { name: "Start" }).click();
    await expect(member.getByRole("list", { name: "Direct messages" }).locator('button[aria-current="page"]')).toHaveCount(1);
    const theirs = await current("member");
    const said = `just you and me ${tag()}`;
    await send(member, said);
    expect((await drive<{ status: number; texts: string[] }>("reads", { user: "outsider", conv: theirs })).texts).toContain(said);

    // The owner: the server does not give it to them, their machine has nothing of it, nor their sidebar.
    expect((await drive<{ status: number }>("reads", { user: "owner", conv: theirs })).status).not.toBe(200);
    expect(await daemon("owner", `/chat/conversations/${theirs}/messages`)).not.toBe(200);
    await expect(sidebarRow("owner", theirs)).toHaveCount(0);
  });

  test("UC-35 [dm] a direct conversation started while another is open takes what is typed in it: the owner's first words to the third person reach them, not the member in the open one ", async () => {
    const owner = page("owner"), member = page("member");
    // The owner's direct conversation with the member, open (New message to them opens it).
    await toInbox(owner);
    await owner.getByRole("button", { name: "New message" }).click();
    let form = owner.getByTestId("create-channel");
    await choose(form.getByTestId("principal-picker"), "person:member", "member");
    await form.getByRole("button", { name: "Start" }).click();
    await expect(owner.getByRole("region", { name: "Direct message" })).toBeVisible();
    const theirs = await current("owner");

    // New message, to the third person alone, from there.
    await owner.getByRole("button", { name: "New message" }).click();
    form = owner.getByTestId("create-channel");
    await choose(form.getByTestId("principal-picker"), "person:outsider", "outsider");
    await form.getByRole("button", { name: "Start" }).click();
    await expect.poll(() => current("owner")).not.toBe(theirs);
    const fresh = await current("owner");
    const said = `for the third person only ${tag()}`;
    await type(owner.getByTestId("composer"), said);

    // Where it went: the third person reads it in the new conversation; the member's has none of it.
    await expect.poll(async () => (await drive<{ texts: string[] }>("reads", { user: "outsider", conv: fresh })).texts).toContain(said);
    expect((await drive<{ texts: string[] }>("reads", { user: "member", conv: theirs })).texts).not.toContain(said);
    await sidebarRow("member", theirs).click();
    await expect(messageRow(member, said)).toHaveCount(0);
    await expect(messageRow(owner, said)).toHaveCount(1);
  });
});

test.describe("attachments", () => {
  test.describe.configure({ mode: "serial" });
  let conv = "";

  test("UC-82 [attachment] a supervisor's file from its worktree, which its owner allowed always, posts unasked with the secret masked, on the member's screen; a path outside its worktree is refused", async () => {
    conv = await channel("files");
    const member = page("member");
    const name = `plan-${tag()}.md`;
    const text = `the plan for the cache reader ${tag()}`;
    const got = await drive<{ said: string; refused: string }>("supervisor-file",
      { conv, name, text, content: `# Plan\ntoken ${SECRET}\n`, saved: true });
    expect(got.refused).not.toBe("");

    await sidebarRow("member", conv).click();
    const row = messageRow(member, text);
    await expect(row).toHaveCount(1);
    const chip = row.getByTestId("chat-file");
    await expect(chip).toContainText(name);
    const [download] = await Promise.all([member.waitForEvent("download"), chip.locator('[data-action="file-download"]').click()]);
    const body = await readFile((await download.path())!, "utf8");
    expect(body).toContain("# Plan");
    expect(body).not.toContain(SECRET);
  });

  test("UC-37 [attachment] the owner attaches a file with a secret: the member's screen shows it masked and downloads it without the secret, twice; taken out of the channel, the member can't get it", async () => {
    const owner = page("owner"), member = page("member");
    await sidebarRow("owner", conv).click();
    const name = `bench-${tag()}.csv`;
    const kept = `shard,ms\nsearch-1,412\ntoken,${SECRET}\n`;
    await owner.getByTestId("composer").getByTestId("chat-file-picker").setInputFiles({ name, mimeType: "text/csv", buffer: Buffer.from(kept) });
    await expect(owner.getByTestId("composer").getByTestId("attachment-chip")).toContainText(name);
    const said = `last night's numbers ${tag()}`;
    await send(owner, said);

    await sidebarRow("member", conv).click();
    const chip = messageRow(member, said).getByTestId("chat-file");
    await expect(chip).toContainText(name);
    const file = await chip.getAttribute("data-file");

    // Download, then again (the second from this machine's copy): the numbers, never the secret.
    for (let i = 0; i < 2; i++) {
      const [download] = await Promise.all([member.waitForEvent("download"), chip.locator('[data-action="file-download"]').click()]);
      expect(download.suggestedFilename()).toBe(name);
      const text = await readFile((await download.path())!, "utf8");
      expect(text).toContain("search-1,412");
      expect(text).not.toContain(SECRET);
    }

    // The owner takes the member out of the channel: it leaves the member's screen, and their machine no
    // longer gives the file.
    const sheet = await members(owner);
    const them = sheet.getByRole("list", { name: "Members" }).locator("li").filter({ hasText: /member/ });
    await them.getByRole("button", { name: /^Remove / }).click();
    await expect(sheet.getByRole("list", { name: "Members" }).locator("li")).toHaveCount(1);
    await sheet.getByRole("button", { name: "Close sheet" }).click();
    await expect(sidebarRow("member", conv)).toHaveCount(0);
    await expect(member.getByTestId("channel-view")).toHaveAttribute("data-state", "missing");
    expect(await daemon("member", `/chat/files/${file}`)).not.toBe(200);
  });
});

test.describe("a supervisor's file asks its owner", () => {
  test.describe.configure({ mode: "serial" });
  // A real session of the owner's, its Claude Code scripted (journeys.json's scripted_claude: file-ask).
  let conv = "", name = "", text = "";

  test("UC-82 [attachment] the owner's supervisor session, its repository linked to the channel, is offered there and posts a file from its worktree with no rule for it: its call answers that it waits for the owner", async () => {
    conv = await channel("asks");
    name = `notes-${tag()}.md`;
    text = `the notes from the cache run ${tag()}`;
    const { agent, repo } = await drive<{ agent: string; repo: string }>("file-ask", { conv, name, text, content: `# Notes\nkey ${SECRET}\n` });
    // Offered to the team (its repository is linked to the channel), then its verb's answer.
    await expect.poll(async () => (await drive<{ conv: string }>("offered", { agent, repo })).conv, FEED_READ).toBe(conv);
    await expect.poll(async () => (await drive<{ said: string }>("offered", { agent, repo })).said, FEED_READ).toContain(`Waiting for your owner to allow ${name}`);
  });

  test("UC-82 [attachment, inbox] a supervisor's file with no saved rule waits for its owner: a card on the owner's Inbox names it, nothing reaches the member before Allow once, then the file posts masked (F-threads-attachments-5)", async () => {
    const owner = page("owner"), member = page("member");
    await toInbox(owner);
    const card = owner.getByTestId("permission-card").filter({ hasText: name });
    await expect(card).toHaveCount(1);
    await sidebarRow("member", conv).click();
    await expect(messageRow(member, text)).toHaveCount(0);

    await card.getByRole("button", { name: "Allow once" }).click();
    await expect(card).toHaveCount(0);
    const row = messageRow(member, text);
    await expect(row).toHaveCount(1);
    const chip = row.getByTestId("chat-file");
    await expect(chip).toContainText(name);
    const [download] = await Promise.all([member.waitForEvent("download"), chip.locator('[data-action="file-download"]').click()]);
    expect(await readFile((await download.path())!, "utf8")).not.toContain(SECRET);
  });
});

test.describe("an attachment's card", () => {
  test.describe.configure({ mode: "serial" });

  test("UC-37 [attachment] a file whose secrets were masked says so on its card, on the sender's screen and the member's (F-threads-attachments-4)", async () => {
    const conv = await channel("card");
    const owner = page("owner"), member = page("member");
    await sidebarRow("owner", conv).click();
    const name = `env-${tag()}.txt`;
    await owner.getByTestId("composer").getByTestId("chat-file-picker").setInputFiles({ name, mimeType: "text/plain", buffer: Buffer.from(`token=${SECRET}\n`) });
    await expect(owner.getByTestId("composer").getByTestId("attachment-chip")).toContainText(name);
    const said = `the env, masked ${tag()}`;
    await send(owner, said);
    await sidebarRow("member", conv).click();
    for (const p of [owner, member]) {
      const chip = messageRow(p, said).getByTestId("chat-file");
      await expect(chip).toContainText(name);
      await expect(chip.locator('[data-field="masked"]')).toBeVisible();
    }
  });
});

test.describe("house style", () => {
  test.describe.configure({ mode: "serial" });

  test("UC-89 [channel] the house style: the message box grows with its text, a message's age reads like 'just now', the body is in Prose's type scale, delete is confirmed in place, settings are a rail", async () => {
    const conv = await channel("style");
    const owner = page("owner"), member = page("member");
    await sidebarRow("owner", conv).click();
    const box = owner.getByTestId("composer").locator("textarea");
    await box.fill("one");
    const low = (await box.boundingBox())!.height;
    await box.fill("one\ntwo\nthree\nfour");
    await expect.poll(async () => (await box.boundingBox())!.height).toBeGreaterThan(low);
    await box.fill("");

    const said = `a note to take back ${tag()}`;
    await send(owner, said);
    const row = messageRow(owner, said);
    await expect(row.locator("time")).toHaveText(/^(just now|\d+ min)$/);
    // Prose's type scale (15px on 24px), as the session view's messages.
    const scale = await row.locator("p").first().evaluate((p) => {
      const s = getComputedStyle(p.parentElement!);
      return `${s.fontSize}/${s.lineHeight}`;
    });
    expect(scale).toBe("15px/24px");

    // Delete asks in place, under the message, with no dialog; Keep keeps it, Delete takes it out on the
    // member's screen too.
    await sidebarRow("member", conv).click();
    await expect(messageRow(member, said)).toHaveCount(1);
    const seq = await row.getAttribute("data-seq");
    await row.hover();
    await row.getByRole("button", { name: "Delete" }).click();
    const confirm = row.locator('[data-state="confirm-delete"]');
    await expect(confirm).toBeVisible();
    await expect(owner.getByRole("dialog")).toHaveCount(0);
    await confirm.getByRole("button", { name: "Keep" }).click();
    await expect(confirm).toHaveCount(0);
    await row.hover();
    await row.getByRole("button", { name: "Delete" }).click();
    await row.locator('[data-state="confirm-delete"]').getByRole("button", { name: "Delete" }).click();
    const theirs = member.getByRole("log", { name: "Messages" }).locator(`[data-testid="message-row"][data-seq="${seq}"]`);
    await expect(theirs).not.toContainText(said);

    // Settings: a rail down the side, not tabs across the top.
    await openSettings(owner, "Notifications");
    await expect(owner.getByRole("tablist", { name: "Settings" })).toHaveAttribute("aria-orientation", "vertical");
    await sidebar(owner).getByRole("button", { name: "← Sessions" }).click();
  });
});
