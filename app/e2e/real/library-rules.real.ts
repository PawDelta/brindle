/* The library-rules journey in a real browser over real daemons: the Library board, its cards, Ask a
   teammate, rule suggestions and Team rules, and Active work, which the board's cards open. Its use cases are
   this journey's in journeys.json; run it with `scripts/team_chat_browser_journey.py --journey library-rules`.

   Each step is a test whose title, a string literal, is "<UC ids> [<mock-up screens>] <what is checked>"
   (as in team-chat.real.ts): the script finds the steps by their titles, statically, for the coverage check.
   A step that fails on a known finding ends its title with "(F-library-rules-<n>)", the finding's id in
   docs/design/team-chat/findings/library-rules.md (see findings/README.md).

   The steps are not serial: one that fails on a known finding must not skip the rest. Playwright starts a new
   worker after a failure, which runs beforeAll again (the same channel, both people's pages opened again), so
   each step makes the plans and sessions it reads through the driver (the script's Driver, its
   `library-rules/...` actions), and finds them by this run's words. */

import { expect, test, type Browser, type BrowserContext, type Locator, type Page } from "@playwright/test";

type Who = "owner" | "member";

const appUrl = (who: Who) => `http://127.0.0.1:${process.env[`E2E_${who.toUpperCase()}_PORT`]}`;

/* What no screen does, done by the script (team_chat_browser_journey.py's Driver). */
async function drive<T>(action: string, body: Record<string, unknown>): Promise<T> {
  const got = await fetch(`${process.env.E2E_DRIVER}/${action}`, { method: "POST", body: JSON.stringify(body) });
  const answer = await got.json();
  if (!got.ok) throw new Error(`the driver's ${action}: ${answer.error ?? got.status}`);
  return answer as T;
}

async function open(browser: Browser, who: Who): Promise<{ context: BrowserContext; page: Page }> {
  const base = appUrl(who);
  const context = await browser.newContext({ baseURL: base,
    storageState: { cookies: [], origins: [{ origin: base, localStorage: [{ name: "brindle.demo.offered", value: "1" }] }] } });
  const page = await context.newPage();
  await page.goto("/");
  const skip = page.getByRole("button", { name: "Skip for now" });
  const inbox = page.getByRole("complementary", { name: "Sidebar" }).getByRole("button", { name: "Inbox" });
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
const made: { channel?: string; conv?: string } = {};
const both = ["owner", "member"] as const;

/* Words of this run, so a step finds only what it made. */
const tag = () => Math.random().toString(36).slice(2, 8);
const sidebar = (who: Who) => page(who).getByRole("complementary", { name: "Sidebar" });
const sidebarRow = (who: Who, conv: string): Locator => page(who).locator(`[data-testid="chat-groups"] button[data-conv="${conv}"]`);

/* The open conversation's message whose words are `text`. */
const messageRow = (p: Page, text: string): Locator =>
  p.getByRole("log", { name: "Messages" }).getByTestId("message-row").filter({ hasText: text });

/* A rule suggestion's card, held by its message's number: its words are in its text box, which goes once it
   is decided. */
async function suggestion(p: Page, text: string): Promise<Locator> {
  const row = messageRow(p, text);
  await expect(row).toHaveCount(1);
  const seq = await row.getAttribute("data-seq");
  return p.getByRole("log", { name: "Messages" }).locator(`[data-testid="message-row"][data-seq="${seq}"]`).getByTestId("rule-suggestion");
}

/* The Inbox, from wherever the person is: the Library's rail takes the sidebar's place, and "← Sessions"
   brings the sidebar back. */
async function inbox(who: Who) {
  const button = sidebar(who).getByRole("button", { name: "Inbox" });
  const back = page(who).getByRole("button", { name: "← Sessions" });
  // A shared design (UC-38's Open) fills the window; its own Inbox button goes back.
  const design = page(who).getByRole("main").getByRole("button", { name: /^Inbox/ });
  await expect(button.or(back).or(design).first()).toBeVisible();
  if (await design.isVisible()) {
    await design.click();
    await expect(button.or(back).first()).toBeVisible();
  }
  if (!(await button.isVisible())) await back.click();
  await button.click();
  await expect(page(who).getByTestId("chat-groups")).toBeVisible();
}

/* Open a conversation from the sidebar: from the Inbox first, so a conversation already open is read again. */
async function openConv(who: Who, conv: string) {
  await inbox(who);
  await sidebarRow(who, conv).click();
  await expect(page(who).getByTestId("channel-header")).toBeVisible();
}

/* The Library from the sidebar's foot, read afresh (from the Inbox first). */
async function library(who: Who) {
  await inbox(who);
  await sidebar(who).getByTestId("library-button").click();
  await expect(page(who).getByTestId("library-rail")).toBeVisible();
}

/* The Library's board: the person picks Board in its View switch (the Library remembers it). */
async function board(who: Who): Promise<Locator> {
  const p = page(who);
  const rail = p.getByTestId("library-rail");
  // Already in the Library: All plans in its rail (by way of Kept docs, this machine's own) lists the plans
  // again, without opening the Library anew.
  if (await rail.isVisible()) {
    await rail.getByRole("button", { name: /^Kept docs/ }).click();
    await rail.getByRole("button", { name: /^All plans/ }).click();
  } else await library(who);
  await p.getByRole("group", { name: "View" }).getByRole("button", { name: "Board" }).click();
  await expect(p.getByTestId("docs")).toHaveAttribute("data-layout", "board");
  return p.getByTestId("library-board");
}

/* A channel's board, from its header's Library entry: the channel's order and builders. The member has no
   checkout of the channel's repository, so the Library from the sidebar has no repository of theirs and shows
   no channel's order (UC-46: only a channel that links this Library's repository orders its board). */
async function channelBoard(who: Who): Promise<Locator> {
  const p = page(who);
  await openConv(who, made.conv!);
  await p.getByTestId("channel-header").getByRole("button", { name: "Library" }).click();
  await expect(p.getByTestId("docs")).toHaveAttribute("data-layout", "board");
  await expect(p.getByTestId("board-channel")).toHaveAttribute("data-conv", made.conv!);
  return p.getByTestId("library-board");
}

const column = (boardOf: Locator, id: string) => boardOf.locator(`section[data-column="${id}"]`);
const card = (boardOf: Locator, id: string, title: string) => column(boardOf, id).locator("[data-card]").filter({ hasText: title });

/* Team rules, from the Library's rail. */
async function teamRules(who: Who): Promise<Locator> {
  const rail = page(who).getByTestId("library-rail");
  // Already in the Library: Team rules reads its rules again from the rail (by way of Kept docs, which is
  // this machine's own); opening the Library anew lists every scope's docs and folders from the server.
  if (await rail.isVisible()) await rail.getByRole("button", { name: /^Kept docs/ }).click();
  else await library(who);
  await rail.getByRole("button", { name: "Team rules" }).click();
  return loadedRules(page(who).getByTestId("team-rules"));
}

/* Team rules, loaded. Opening it sends two reads at once, and the daemon sometimes fails one of them
   (F-library-rules-8, proved by its own step in part 6): the screen then shows its failed alert. As the
   person would, press its Try again, once and only while that alert shows; each press is logged, so the
   run's output counts how often F-8 hit. Any other failure, or a second, still fails the step. */
async function loadedRules(rules: Locator): Promise<Locator> {
  await expect(rules).toHaveAttribute("data-state", /^(loaded|failed)$/);
  if ((await rules.getAttribute("data-state")) === "failed") {
    const info = test.info();
    console.log(`F-library-rules-8: pressed Try again on Team rules in ${info.project.name}: ${info.title}`);
    await rules.getByRole("alert").getByRole("button", { name: "Try again" }).click();
  }
  await expect(rules).toHaveAttribute("data-state", "loaded");
  return rules;
}

const rule = (rules: Locator, text: string) => rules.locator("li[data-decision]").filter({ hasText: text });

/* The other person's Team rules once their daemon holds the change: it reads the team's rules from its own
   copy, which follows the server's a few seconds later. The driver waits on the daemon (no server call), and
   the screen is opened once: opening the Library again and again costs the server's limit. `wait`: a rule
   whose text has `has`, none with `gone`, or `caught_up` with the other person's version. */
async function rulesOf(who: Who, wait: { has?: string; gone?: string; caught_up?: boolean }): Promise<Locator> {
  await drive("library-rules/rules", { who, ...wait });
  return teamRules(who);
}

/* The channel's Active work panel, open. */
async function activeWork(who: Who, conv: string): Promise<Locator> {
  await openConv(who, conv);
  const p = page(who);
  await p.getByTestId("active-work-toggle").click();
  const work = p.getByTestId("active-work");
  await expect(work).toHaveAttribute("data-state", "loaded");
  return work;
}

/* Refresh Active work until `check` holds: the owner's daemon offers a session to the server on its own
   pace (the uploader's pass), so the member's screen sees it some seconds later. */
async function until(work: Locator, check: () => Promise<void>) {
  await expect(async () => {
    await work.getByRole("button", { name: "Refresh" }).click();
    await expect(work).toHaveAttribute("data-state", "loaded");
    await check();
  }).toPass({ intervals: [3_000], timeout: 90_000 });
}

/* The journey runs in six parts, each against a server and daemons of its own (E2E_PART, from the script;
   journeys.json's `parts`): the server allows a caller 120 signed-in calls a minute, and the owner's daemon
   makes the plans, sessions and rules of every step besides the owner's own screen. Part 5 is the step that
   opens the Library again and again (F-library-rules-6), on its own so it spends no other step's calls.
   Part 6 is the step that reads Team rules many times at once (F-library-rules-8), on its own so its
   daemon errors land in no other step. Unset, all run here. */
const PART = process.env.E2E_PART ?? "";
function step(part: 1 | 2 | 3 | 4 | 5 | 6, title: string, body: () => Promise<void>) {
  if (!PART || PART === String(part)) test(title, body);
}

type Plan = { doc: string; plan: string; title: string; root: string };
const plan = (stage: string, title: string, conv = made.conv) => drive<Plan>("library-rules/plan", { conv, stage, title });

test.beforeAll(async ({ browser }, info) => {
  // The run's one channel, made the first time and the same after a failure's new worker.
  const got = await drive<{ channel: string; conv: string }>("library-rules/channel",
    { name: `rules-${info.project.name}-${tag()}` });
  made.channel = got.channel;
  made.conv = got.conv;
  people.owner = await open(browser, "owner");
  people.member = await open(browser, "member");
  for (const who of both) await expect(sidebarRow(who, made.conv!)).toHaveCount(1);
});

test.afterAll(async () => {
  for (const who of both) await people[who]?.context.close();
});

step(1, "UC-87 [sidebar] the Library button at the foot of the sidebar opens the Library", async () => {
  await library("member");
  await expect(page("member").getByTestId("docs")).toBeVisible();
});

step(1, "UC-45 [sidebar, backlog] the Library opens on its board", async () => {
  await library("member");
  await expect(page("member").getByTestId("docs")).toHaveAttribute("data-layout", "board");
});

step(1, "UC-45 [channel, backlog] the channel header's Library entry opens the board", async () => {
  await openConv("owner", made.conv!);
  const entry = page("owner").getByTestId("channel-header").getByRole("button", { name: "Library" });
  await expect(entry).toBeVisible();
  await entry.click();
  await expect(page("owner").getByTestId("library-board")).toBeVisible();
  // The board is that channel's: it says so (UC-46, the order is the channel's).
  await expect(page("owner").getByTestId("board-channel")).toHaveAttribute("data-conv", made.conv!);
  await expect(page("owner").getByTestId("board-channel")).toContainText(made.channel!);
});

step(1, "UC-88, UC-45 [backlog] Team rules is the entry beside Decisions in the Library's rail and opens the team's rules", async () => {
  await library("owner");
  const rail = page("owner").getByTestId("library-rail");
  const rows = await rail.getByRole("button").allInnerTexts();
  const at = rows.findIndex((r) => r.includes("Decisions"));
  expect(at).toBeGreaterThanOrEqual(0);
  expect(rows[at + 1]).toContain("Team rules");
  await rail.getByRole("button", { name: "Team rules" }).click();
  await expect(rail.getByRole("button", { name: "Team rules" })).toHaveAttribute("aria-current", "page");
  await loadedRules(page("owner").getByTestId("team-rules"));
});

step(1, "UC-55 [backlog] the owner adds a team rule; the member's Team rules shows it and who changed it", async () => {
  const text = `Run the index tests before a merge ${tag()}`;
  const rules = await teamRules("owner");
  await rules.getByRole("button", { name: "Add a rule" }).click();
  const form = page("owner").getByTestId("team-rule-form");
  await form.getByRole("textbox", { name: "Rule" }).fill(text);
  await form.getByRole("radio", { name: "Every repository the team works in" }).check();
  await form.getByRole("button", { name: "Save rule" }).click();
  await expect(rule(rules, text)).toHaveCount(1);
  await expect(rules.getByTestId("team-rules-undo")).toBeVisible();

  const theirs = await rulesOf("member", { has: text });
  await expect(rule(theirs, text)).toHaveCount(1);
  await expect(rule(theirs, text)).toContainText(/every repository the team works in/i);
  await expect(theirs.getByTestId("team-rules-changed")).toContainText("owner");
});

step(1, "UC-55 [backlog] the member edits a rule's text and scope, removes it and undoes that; each change shows on the owner's screen with who made it", async () => {
  const text = `Keep the parser's fixtures small ${tag()}`;
  const rules = await teamRules("owner");
  await rules.getByRole("button", { name: "Add a rule" }).click();
  const added = page("owner").getByTestId("team-rule-form");
  await added.getByRole("textbox", { name: "Rule" }).fill(text);
  await added.getByRole("button", { name: "Save rule" }).click();
  await expect(rule(rules, text)).toHaveCount(1);

  // The member's Edit: new words, and the rule moves to some repositories only.
  const edited = `${text}, under 1 MB`;
  const theirs = await rulesOf("member", { has: text });
  await expect(rule(theirs, text)).toHaveCount(1);
  const name = await rule(theirs, text).getAttribute("data-decision");
  await theirs.getByRole("button", { name: `Edit ${name}` }).click();
  const form = page("member").getByTestId("team-rule-form");
  await form.getByRole("textbox", { name: "Rule" }).fill(edited);
  await form.getByRole("radio", { name: "Some repositories" }).check();
  await form.getByRole("checkbox").first().check();
  await form.getByRole("button", { name: "Save rule" }).click();
  await expect(rule(theirs, edited)).toHaveCount(1);

  const mine = await rulesOf("owner", { has: edited });
  await expect(rule(mine, edited)).toHaveCount(1);
  await expect(rule(mine, edited)).not.toContainText(/every repository the team works in/i);
  await expect(mine.getByTestId("team-rules-changed")).toContainText("member");

  // Remove, then Undo: the rule is back, on both screens.
  await theirs.getByRole("button", { name: `Remove ${name}` }).first().click();
  await expect(rule(theirs, edited)).toHaveCount(0);
  await theirs.getByTestId("team-rules-undo").getByRole("button", { name: "Undo" }).click();
  await expect(rule(theirs, edited)).toHaveCount(1);
  const after = await rulesOf("owner", { caught_up: true });
  await expect(rule(after, edited)).toHaveCount(1);
  await expect(after.getByTestId("team-rules-changed")).toContainText("member");
});

step(1, "UC-54, UC-88 [channel] a rule suggestion in the channel: the owner picks a scope and adds it; Open Team rules shows it, and the member's Team rules has it", async () => {
  const summary = `Run pytest tests/index before changing index.py ${tag()}`;
  await drive("library-rules/findings", { conv: made.conv, summary });
  await openConv("owner", made.conv!);
  const card = await suggestion(page("owner"), summary);
  await expect(card).toHaveAttribute("data-state", "open");
  await expect(card.getByRole("radio")).toHaveCount(3);
  await expect(card.getByRole("radio", { name: "This channel's linked repositories" })).toBeChecked();
  await card.getByRole("radio", { name: "Every repository the team works in" }).check();
  await card.getByRole("button", { name: "Add as a team rule" }).click();
  await expect(card).toHaveAttribute("data-state", "added");
  // A second click: the card no longer offers Add.
  await expect(card.getByRole("button", { name: "Add as a team rule" })).toHaveCount(0);
  await card.getByRole("button", { name: "Open Team rules" }).click();
  const rules = await loadedRules(page("owner").getByTestId("team-rules"));
  await expect(rule(rules, summary)).toHaveCount(1);

  // The member's screen: the suggestion in the channel, and the rule in Team rules.
  await openConv("member", made.conv!);
  await expect(messageRow(page("member"), summary).getByTestId("rule-suggestion")).toHaveCount(1);
  await expect(rule(await rulesOf("member", { has: summary }), summary)).toHaveCount(1);
});

step(1, "UC-54 [channel] Not now closes a rule suggestion and adds no rule", async () => {
  const summary = `Pin the tokenizer's model version ${tag()}`;
  await drive("library-rules/findings", { conv: made.conv, summary });
  await openConv("member", made.conv!);
  const card = await suggestion(page("member"), summary);
  await card.getByRole("button", { name: "Not now" }).click();
  await expect(card).toHaveAttribute("data-state", "not_now");
  await expect(card.getByRole("button", { name: "Not now" })).toHaveCount(0);
  await expect(rule(await teamRules("owner"), summary)).toHaveCount(0);
});

/* Part 2's Active work steps come before its steps that open the owner's Library, whose calls would spend
   the owner's minute (F-library-rules-6) while the owner's Active work reads the channel's work. */
step(2, "UC-16, UC-86 [active-work] the owner's session shows in the member's Active work under the owner, labelled by its repository, with its tag, branch, state, Tell and Check status; the owner's own screen marks it theirs", async () => {
  const branch = `feat/cache-${tag()}`;
  const { root } = await drive<{ root: string }>("library-rules/local-session", { conv: made.conv, branch });
  const work = await activeWork("member", made.conv!);
  const row = work.locator('[data-testid="work-person"][data-sub="owner"]').locator(`[data-testid="work-row"][data-session="${root}"]`);
  await until(work, () => expect(row).toHaveCount(1));
  await expect(row.locator('[data-field="repo"]')).toHaveText("github.com/acme/search");
  await expect(row.getByTestId("work-open")).toContainText(branch.split("/")[1]);
  await expect(row).toContainText(branch);
  await expect(row.locator('[data-field="state"]')).not.toBeEmpty();
  await expect(row.getByTestId("work-tell")).toBeVisible();
  await row.getByTestId("work-status").click();
  await expect(page("member").getByTestId("status-records")).toBeVisible();
  await page("member").getByRole("button", { name: "Done" }).click();

  const mine = await activeWork("owner", made.conv!);
  const own = mine.locator(`[data-testid="work-row"][data-session="${root}"]`);
  await until(mine, () => expect(own).toHaveAttribute("data-mine", "true"));
});

step(2, "UC-17 [active-work, backlog] Active work's Library link opens the Library", async () => {
  const work = await activeWork("member", made.conv!);
  await work.getByRole("button", { name: "Library" }).click();
  await expect(page("member").getByTestId("library-rail")).toBeVisible();
  await expect(page("member").getByTestId("docs")).toBeVisible();
});

step(2, "UC-17 [active-work, backlog] a row whose session builds a plan names the plan, and the name opens its card on the board", async () => {
  const built = await plan("building", "Cache the index");
  const work = await activeWork("member", made.conv!);
  const row = work.locator(`[data-testid="work-row"][data-session="${built.root}"]`);
  // The owner's daemon names the plan in the session's status at its next pass once the plan is shared, which
  // can come after the pass that first offered the session: Refresh until the row names it.
  await until(work, async () => {
    await expect(row).toHaveCount(1);
    await expect(row.getByTestId("work-plan")).toContainText(built.title);
  });
  await row.getByTestId("work-plan").click();
  await expect(card(page("member").getByTestId("library-board"), "building", built.title)).toHaveAttribute("data-focused", "true");
});

step(4, "UC-51 [backlog, active-work] a card in Building names the session building it, and the name opens its row in Active work", async () => {
  const built = await plan("building", "Shard the index");
  const theirs = await channelBoard("member");
  const building = card(theirs, "building", built.title);
  await expect(building).toHaveCount(1);
  await expect(building.getByTestId("card-builder")).toBeVisible();
  await building.getByTestId("card-builder").click();
  await expect(page("member").locator(`[data-testid="work-row"][data-session="${built.root}"]`)).toBeVisible();
});

step(2, "UC-69 [active-work] a session private from its start never shows in Active work; one switched to private leaves its running rows", async () => {
  const hidden = await drive<{ root: string }>("library-rules/local-session", { conv: made.conv, branch: `scratch-${tag()}`, private: true });
  const shown = await drive<{ root: string }>("library-rules/local-session", { conv: made.conv, branch: `feat/tokens-${tag()}` });
  const work = await activeWork("member", made.conv!);
  const running = (root: string) => work.locator('[data-testid="work-person"]').locator(`[data-testid="work-row"][data-session="${root}"]`);
  await until(work, () => expect(running(shown.root)).toHaveCount(1));
  // The daemon's pass that offered the second session read the first, private one too.
  await expect(work.locator(`[data-testid="work-row"][data-session="${hidden.root}"]`)).toHaveCount(0);

  await drive("library-rules/session-private", { root: shown.root });
  await until(work, () => expect(running(shown.root)).toHaveCount(0));
  await expect(work.locator(`[data-testid="work-row"][data-session="${hidden.root}"]`)).toHaveCount(0);
});

step(2, "UC-67 [channel, active-work] a channel whose linked repository has no sessions shows Active work's empty line on both screens", async () => {
  const billing = (await drive<{ conv: string }>("channel", { name: `billing-${tag()}` })).conv;
  await drive("library-rules/link", { conv: billing, address: "github.com/acme/billing" });
  for (const who of both) {
    await expect(sidebarRow(who, billing)).toHaveCount(1);
    const work = await activeWork(who, billing);
    await expect(work.getByTestId("work-empty")).toBeVisible();
    await expect(work.getByTestId("work-row")).toHaveCount(0);
  }
});

step(2, "UC-85 [channel, backlog] an outside agent's proposed rule is the rule suggestion marked with its name; nothing changes until the member adds it", async () => {
  await drive("library-rules/agent", { conv: made.conv });
  const text = `Pin every parser dependency ${tag()}`;
  const { proposal } = await drive<{ proposal: string }>("library-rules/propose",
    { area: "rules", body: { scope: "org", text, why: "the 2.4 upgrade broke the build" } });
  await openConv("member", made.conv!);
  const card = page("member").locator(`[data-testid="rule-suggestion"][data-proposal="${proposal}"]`);
  await expect(card.locator('[data-field="proposed-by"]')).toHaveText("Rule proposed by planner-bot");
  await expect(card).toContainText(text);
  await expect(card.locator('[data-field="scope"]')).toContainText("Every repository the team works in");
  await expect(rule(await teamRules("owner"), text)).toHaveCount(0);

  await openConv("member", made.conv!);
  await card.getByRole("button", { name: "Add as a team rule" }).click();
  await expect(card).toHaveAttribute("data-state", "added");
  await expect(rule(await rulesOf("owner", { has: text }), text)).toHaveCount(1);
});

step(2, "UC-84 [backlog] an outside agent's Library proposal is a Drafting card marked with its name; it is in the Library only once the member approves it", async () => {
  await drive("library-rules/agent", { conv: made.conv });
  const title = `Nightly fuzzing ${tag()}`;
  const { proposal } = await drive<{ proposal: string }>("library-rules/propose",
    { area: "library", body: { what: "backlog_item", title, text: "Fuzz the parser nightly.", channel: made.conv } });
  // A plan, so the board has a card and is drawn.
  await plan("drafting", "Fuzz corpus");
  const theirs = await board("member");
  const card = column(theirs, "drafting").locator(`[data-testid="library-proposal"][data-proposal="${proposal}"]`);
  await expect(card.locator('[data-field="proposed-by"]')).toHaveText("Proposed by planner-bot");
  await expect(card).toContainText(title);
  await expect(theirs.locator("[data-card]").filter({ hasText: title })).toHaveCount(0);

  await card.getByRole("button", { name: "Approve" }).click();
  await expect(card).toHaveAttribute("data-state", "approved");
  const mine = await board("owner");
  await expect(mine.locator(`[data-testid="library-proposal"][data-proposal="${proposal}"]`)).toHaveCount(0);
  await library("member");
  await expect(page("member").getByTestId("docs").getByText(title).first()).toBeVisible();
});

step(3, "UC-38, UC-36 [channel, library-link] the owner links a shared plan into a message; the member's card shows its title and kind and opens it", async () => {
  const shared = await plan("approved", "Retire the v1 reader");
  await openConv("owner", made.conv!);
  const owner = page("owner");
  await owner.getByRole("button", { name: "Link a Library document" }).click();
  const pick = owner.getByRole("combobox", { name: "Library document to link" });
  await expect(pick.locator(`option[value="${shared.doc}"]`)).toHaveCount(1);
  await pick.selectOption(shared.doc);
  await expect(owner.getByTestId("library-linked")).toHaveAttribute("data-doc", shared.doc);
  const said = `the plan to retire the reader ${tag()}`;
  await owner.getByTestId("composer").locator("textarea").fill(said);
  await owner.getByTestId("composer").locator("textarea").press("Enter");
  await expect(messageRow(owner, said)).toHaveCount(1);

  await openConv("member", made.conv!);
  const theirs = messageRow(page("member"), said).getByTestId("chat-library-card");
  await expect(theirs).toHaveAttribute("data-doc", shared.doc);
  await expect(theirs).toHaveAttribute("data-access", "open");
  await expect(theirs).toContainText(shared.title);
  await theirs.getByRole("button", { name: "Open" }).click();
  await expect(page("member").getByText(shared.title).first()).toBeVisible();
  await expect(page("member").getByTestId("chat-library-card")).toHaveCount(0);
});

step(3, "UC-36 [library-link] a member who may not read the linked plan sees its title and kind and asks for access; the request is in the owner's Inbox (F-library-rules-7)", async () => {
  const closed = await plan("drafting", "Billing ledger");
  await openConv("owner", made.conv!);
  const owner = page("owner");
  await owner.getByRole("button", { name: "Link a Library document" }).click();
  await owner.getByRole("combobox", { name: "Library document to link" }).selectOption(closed.doc);
  const said = `the ledger plan ${tag()}`;
  await owner.getByTestId("composer").locator("textarea").fill(said);
  await owner.getByTestId("composer").locator("textarea").press("Enter");
  await expect(messageRow(owner, said)).toHaveCount(1);
  await drive("library-rules/unshare", { plan: closed.plan, doc: closed.doc });

  await openConv("member", made.conv!);
  const theirs = messageRow(page("member"), said).getByTestId("chat-library-card");
  await expect(theirs).toHaveAttribute("data-access", "closed");
  await expect(theirs).toContainText(closed.title);
  await expect(theirs.getByRole("button", { name: "Open" })).toHaveCount(0);
  await theirs.getByRole("button", { name: "Ask for access" }).click();
  await expect(theirs.getByRole("button", { name: "Asked" })).toBeDisabled();

  // The request reaches the plan's author as the Library's access request (spec.md 5.8: the existing
  // access_requested Inbox row); this part's only one.
  await inbox("owner");
  await expect(page("owner").locator('[data-testid="inbox-row"][data-kind="access_requested"]')).toHaveCount(1);
  // The card shows "Asked" straight away and goes back to "Ask for access" if the request fails: once the
  // owner has it, the member's card still says Asked.
  await expect(theirs.getByRole("button", { name: "Asked" })).toBeDisabled();
});

/* Ask a teammate on an approved plan's card: the owner asks the member in the run's channel. */
async function askTeammate(title: string) {
  const mine = await board("owner");
  const approved = card(mine, "approved", title);
  await approved.getByRole("button", { name: "Ask a teammate…" }).click();
  await approved.getByRole("combobox", { name: "Conversation to ask in" }).selectOption(made.conv!);
  const to = approved.getByRole("combobox", { name: "Teammate to ask" });
  await expect(to.locator('option[value="member"]')).toHaveCount(1);
  await to.selectOption("member");
  await approved.getByRole("button", { name: "Ask", exact: true }).click();
  await expect(approved.locator('[data-state="asked"]')).toBeVisible();
  // A second click: the card says it was asked and offers no second Ask.
  await expect(approved.getByRole("button", { name: "Ask a teammate…" })).toHaveCount(0);
}

const request = (who: Who, title: string) => page(who).locator('[data-kind="work_request"]').filter({ hasText: title });

/* The request's own page, from its card in the channel: Open once the card shows the request read (as the
   person sees it before pressing Open), not while the channel's messages are still coming in. */
async function openRequest(who: Who, title: string): Promise<Locator> {
  await openConv(who, made.conv!);
  const card = request(who, title);
  await expect(card.getByTestId("work-request")).toBeVisible();
  await card.getByRole("button", { name: "Open" }).click();
  return page(who).getByTestId("work-request-page").getByTestId("work-request");
}

step(3, "UC-48 [backlog, channel] Ask a teammate on an approved card sends the member a request to take the plan; the member accepts and the answer comes back to the owner", async () => {
  const shared = await plan("approved", "Billing plan");
  await askTeammate(shared.title);

  await openConv("member", made.conv!);
  const theirs = request("member", shared.title).getByTestId("work-request");
  await expect(theirs).toContainText("asks you to take a plan");
  await expect(theirs).toHaveAttribute("data-state", "submitted");
  await theirs.getByRole("button", { name: "Accept" }).click();
  await expect(theirs).not.toHaveAttribute("data-state", "submitted");
  await expect(theirs.getByRole("button", { name: "Accept" })).toHaveCount(0);

  const answer = await openRequest("owner", shared.title);
  await expect(answer).not.toHaveAttribute("data-state", "submitted");
  await expect(answer.locator('[data-exchange="accepted"]')).toHaveCount(1);
});

step(3, "UC-49 [backlog] a request to take a plan: the member rejects it with a reason in the reason form, and the owner reads the reason", async () => {
  const shared = await plan("approved", "Tokenizer plan");
  await askTeammate(shared.title);
  const reason = `I am on the billing migration this week ${tag()}`;

  await openConv("member", made.conv!);
  const theirs = request("member", shared.title).getByTestId("work-request");
  await theirs.getByRole("button", { name: "Reject" }).click();
  const form = theirs.getByTestId("request-reject");
  await expect(form.getByRole("button", { name: "Reject" })).toBeDisabled();
  await form.getByRole("textbox", { name: "Why are you rejecting it?" }).fill(reason);
  await form.getByRole("button", { name: "Reject" }).click();
  await expect(theirs).toHaveAttribute("data-state", "rejected");

  const answer = await openRequest("owner", shared.title);
  await expect(answer).toHaveAttribute("data-state", "rejected");
  await expect(answer.locator('[data-exchange="rejected"]')).toContainText(reason);
});

step(4, "UC-46, UC-52 [backlog] a card's arrows move it to the top of Approved; the order stays after reload and the member sees it with who changed it", async () => {
  const first = await plan("approved", "Billing cutover");
  const nightly = await plan("approved", "Nightly check");
  const mine = await board("owner");
  // Opened from the sidebar, the board shows the order of the channel it picked, and names it.
  await expect(mine.getByTestId("board-channel")).toContainText(made.channel!);
  await expect(card(mine, "approved", first.title)).toHaveCount(1);
  await expect(card(mine, "approved", nightly.title)).toHaveCount(1);
  const titles = async (b: Locator) => column(b, "approved").locator("[data-card]").allInnerTexts();
  // The plan moved is whichever of the two is not the column's first card now (two made within a second can
  // list either way first), so the arrows have to move it.
  const moved = (await titles(mine))[0].includes(first.title) ? nightly : first;
  const up = mine.getByRole("button", { name: `Move ${moved.title} up` });
  await expect(up).toBeVisible();
  expect((await titles(mine))[0]).not.toContain(moved.title);
  // Up, from the keyboard, until it is the column's first card.
  for (let n = (await titles(mine)).length; n > 0 && !(await titles(mine))[0].includes(moved.title); n--) {
    await up.focus();
    await up.press("Enter");
  }
  expect((await titles(mine))[0]).toContain(moved.title);
  await page("owner").reload();
  const reloaded = await board("owner");
  await expect(card(reloaded, "approved", moved.title)).toHaveCount(1);
  expect((await titles(reloaded))[0]).toContain(moved.title);
  await expect(mine.getByTestId("board-order-note")).toContainText("owner");

  const theirs = await channelBoard("member");
  await expect(theirs.getByTestId("board-channel")).toContainText(made.channel!);
  await expect(card(theirs, "approved", moved.title)).toHaveCount(1);
  expect((await titles(theirs))[0]).toContain(moved.title);
  await expect(theirs.getByTestId("board-order-note")).toContainText("owner");
});

step(4, "UC-47 [backlog] dragging a card to another column is refused with an explanation", async () => {
  const drafted = await plan("drafting", "Snapshot reader");
  const mine = await board("owner");
  await expect(mine.getByTestId("board-channel")).toContainText(made.channel!);
  // The plan is shared with the team, so it is In review once the board has read its record
  // (libraryStages.stageOf; Drafting until then): the drag starts from the column it settles in, once the
  // channel's order is read (a card can be dragged only then).
  const from = card(mine, "in-review", drafted.title);
  await expect(from).toHaveCount(1);
  await expect(from).toHaveAttribute("draggable", "true");
  await from.dragTo(column(mine, "approved"));
  await expect(mine.getByTestId("board-order-note")).toBeVisible();
  await expect(card(mine, "in-review", drafted.title)).toHaveCount(1);
  await expect(card(mine, "approved", drafted.title)).toHaveCount(0);
});

step(4, "UC-50 [backlog] Take it on an approved plan makes the member its owner, on both screens", async () => {
  // The owner's plan, shared with the organization to edit and released by the owner (a plan with an owner
  // can't be taken), so the member may take it.
  const shared = await drive<Plan>("library-rules/plan", { conv: made.conv, stage: "approved", title: "Release notes plan", access: "edit" });
  const theirs = await board("member");
  const approved = card(theirs, "approved", shared.title);
  await approved.getByRole("button", { name: "Take it" }).click();
  await expect(approved.getByRole("button", { name: "Take it" })).toHaveCount(0);
  // Its owner line names the member: theirs on the member's screen, the member's on the owner's.
  const owner = approved.locator('[data-field="owner"]');
  await expect(owner).toHaveAttribute("data-owner", "member");
  await expect(owner).toHaveAttribute("data-mine", "true");
  const mine = await board("owner");
  const theirsSeen = card(mine, "approved", shared.title).locator('[data-field="owner"]');
  await expect(theirsSeen).toHaveAttribute("data-owner", "member");
  await expect(theirsSeen).not.toHaveAttribute("data-mine", "true");
  await expect(card(mine, "approved", shared.title).getByRole("button", { name: "Take it" })).toHaveCount(0);
});

step(5, "UC-45 [backlog] the Library opened four times in a minute still shows a shared, approved plan in Approved on its board (F-library-rules-6)", async () => {
  const shared = await plan("approved", "Index cleanup");
  const p = page("owner");
  // As a person goes back and forth: Inbox, then Library, its board, four times over.
  for (let n = 0; n < 4; n++) {
    await library("owner");
    await p.getByRole("group", { name: "View" }).getByRole("button", { name: "Board" }).click();
    await expect(p.getByTestId("docs")).toHaveAttribute("data-layout", "board");
    await expect(card(p.getByTestId("library-board"), "approved", shared.title)).toHaveCount(1);
  }
});

step(6, "UC-55 [backlog] Team rules read in several of the owner's windows at once answers every one of them (F-library-rules-8)", async () => {
  // One open of Team rules sends two reads at once; a person with a few windows open sends more. Twenty let
  // go together by the driver: one page can't, as a browser sends at most six to one host at a time.
  const { statuses } = await drive<{ statuses: number[] }>("library-rules/rules-at-once", { n: 20 });
  expect(statuses).toEqual(Array(20).fill(200));
});
