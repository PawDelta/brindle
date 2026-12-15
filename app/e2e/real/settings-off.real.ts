/* The settings-off journey in a real browser over real daemons: organization settings, chips and person
   cards, Team chat switched off; notification settings and marks, Slack, session tags. Its use cases are this
   journey's in journeys.json; run it with `scripts/team_chat_browser_journey.py --journey settings-off`.

   Each step is a test whose title, a string literal, is "<UC ids> [<mock-up screens>] <what is checked>"
   (as in team-chat.real.ts): the script finds the steps by their titles, statically, for the coverage check.
   A step that fails on a known finding ends its title with "(F-settings-off-<n>)", the finding's id in
   docs/design/team-chat/findings/settings-off.md (see findings/README.md).

   The steps run in order, one worker, but not as a serial describe: a step that fails (a known finding
   among them) does not skip the rest. Playwright starts a fresh worker after a failure, so nothing a step
   needs is kept only in memory: what several steps share (a channel, a session of the owner's, an outside
   agent) is made again, lazily, by the step that finds it missing. A step that changes an organization
   setting puts it back through the driver in `finally`, so the next step starts from the seed's. */

import { expect, test, type Browser, type BrowserContext, type Locator, type Page } from "@playwright/test";

type Who = "owner" | "member";

const appUrl = (who: Who) => `http://127.0.0.1:${process.env[`E2E_${who.toUpperCase()}_PORT`]}`;

/* What no screen does (Slack's side, an outside agent's call, a session that runs no model), done by the
   script through its driver (scripts/team_chat_journeys/settings-off.py). */
async function drive<T>(action: string, body: Record<string, unknown> = {}): Promise<T> {
  const got = await fetch(`${process.env.E2E_DRIVER}/${action}`, { method: "POST", body: JSON.stringify(body) });
  const answer = await got.json();
  if (!got.ok) throw new Error(`the driver's ${action}: ${answer.error ?? got.status}`);
  return answer as T;
}

/* A person's daemon answering a route directly, with their token: what the daemon itself says (UC-92). */
async function daemon(who: Who, path: string): Promise<{ status: number; body: Record<string, unknown> }> {
  const got = await fetch(`${process.env[`E2E_${who.toUpperCase()}_DAEMON`]}/v1${path}`, {
    headers: { Authorization: `Bearer ${process.env[`E2E_${who.toUpperCase()}_TOKEN`]}` },
  });
  return { status: got.status, body: (await got.json().catch(() => ({}))) as Record<string, unknown> };
}

/* The seed's organization settings for Team chat: a step that changes one puts them back. */
const SEED_SETTINGS = { team_chat: true, slack: true, outside_agents: false, agent_work_requests: false,
  private_channels: true, create_channels: "everyone" };
const resetSettings = () => drive("settings", SEED_SETTINGS);

/* The app's first screen, made ready as a person who has been here before would: a fresh daemon asks for
   a permission preset and New session offers its walkthrough, which they skip; then the Inbox, where the
   whole sidebar is. */
async function ready(page: Page) {
  const skip = page.getByRole("button", { name: "Skip for now" });
  const sidebar = page.getByRole("complementary", { name: "Sidebar" });
  const inbox = sidebar.getByRole("button", { name: "Inbox" });
  const walkthrough = page.getByRole("dialog", { name: "Walkthrough" });
  await expect(inbox.or(skip).or(walkthrough).first()).toBeVisible();
  if (await skip.isVisible()) await skip.click();
  if (await walkthrough.isVisible().catch(() => false)) await walkthrough.getByRole("button", { name: "Skip" }).click();
  else {
    // The walkthrough opens a moment after New session: give it that moment once, then go on without it.
    await walkthrough.waitFor({ state: "visible", timeout: 3_000 }).then(
      () => walkthrough.getByRole("button", { name: "Skip" }).click(), () => undefined);
  }
  await inbox.click();
  await expect(page.getByTestId("chat-groups")).toBeVisible();
}

async function open(browser: Browser, who: Who): Promise<{ context: BrowserContext; page: Page }> {
  const base = appUrl(who);
  // A person who has already decided on the first-launch demo offer (Onboarding/Demo.tsx readDemoOffered).
  const context = await browser.newContext({ baseURL: base,
    storageState: { cookies: [], origins: [{ origin: base, localStorage: [{ name: "brindle.demo.offered", value: "1" }] }] } });
  const page = await context.newPage();
  await page.goto("/");
  await ready(page);
  return { context, page };
}

const people: Partial<Record<Who, { context: BrowserContext; page: Page }>> = {};
const page = (who: Who) => people[who]!.page;

/* Words of this run, so a step finds only what it sent. */
const tag = () => Math.random().toString(36).slice(2, 8);

const sidebar = (p: Page) => p.getByRole("complementary", { name: "Sidebar" });
const sidebarRow = (who: Who, conv: string): Locator => page(who).locator(`[data-testid="chat-groups"] button[data-conv="${conv}"]`);
const inboxBadge = (p: Page) => sidebar(p).getByTestId("inbox-badge");

/* The open conversation's message whose words are `text`. */
const messageRow = (p: Page, text: string): Locator =>
  p.getByRole("log", { name: "Messages" }).getByTestId("message-row").filter({ hasText: text });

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

/* Send with an @mention of `handle` picked from the mention picker, as a person types it. */
async function mention(p: Page, handle: string, words: string) {
  const box = p.getByTestId("composer").locator("textarea");
  await box.click();
  await box.pressSequentially(`@${handle.slice(0, 4)}`);
  await p.getByTestId("mention-list").locator(`[role="option"][data-key="${handle}"]`).click();
  await box.pressSequentially(words);
  await box.press("Enter");
  await expect(messageRow(p, words)).toContainText(`@${handle}`);
}

/* Settings, behind the person's name at the foot of the sidebar, at `tab` in its rail. */
async function settings(p: Page, tab: string) {
  await sidebar(p).getByTestId("profile-pill").click();
  await sidebar(p).getByRole("tablist", { name: "Settings" }).getByRole("tab", { name: tab, exact: true }).click();
}

/* To the Inbox, where the whole sidebar is: from Settings through its "← Sessions", from anywhere else
   directly. */
async function leaveSettings(p: Page) {
  const back = sidebar(p).getByRole("button", { name: "← Sessions" });
  if (await back.isVisible()) await back.click();
  await sidebar(p).getByRole("button", { name: "Inbox" }).click();
  await expect(p.getByTestId("chat-groups").or(sidebar(p).getByText("Team chat is off")).first()).toBeVisible();
}

/* One row of Organization settings changed to `value` with its Change, a choice and Save. */
async function orgSet(p: Page, id: string, name: string, value: string) {
  const row = p.getByTestId(`org-setting-${id}`);
  await row.getByRole("button", { name: `Change ${name}` }).click();
  await expect(row).toHaveAttribute("data-state", "editing");
  await row.getByRole("radio", { name: new RegExp(`^${value}\\b`) }).check();
  await row.getByRole("button", { name: "Save for everyone" }).click();
  await expect(row).toHaveAttribute("data-state", "reading");
  await expect(row).toContainText(value);
}

/* The person's handle, as their daemon knows it. */
async function handleOf(who: Who): Promise<string> {
  const me = (await daemon(who, "/chat")).body.me as { handle?: string } | undefined;
  expect(me?.handle, `${who}'s handle`).toBeTruthy();
  return me!.handle!;
}

/* What several steps share, made again by the step that finds it missing (see the head of this file). */
const made: {
  channel?: { conv: string; name: string };
  general?: string;
  session?: { root: string; tag: string; address: string; goal: string };
  update?: string;
  agent?: { name: string; token: string };
} = {};

/* A private channel of the owner's with the member in it, on both sidebars. */
async function channel(): Promise<{ conv: string; name: string }> {
  if (!made.channel) {
    const name = `settings-${tag()}`;
    const { conv } = await drive<{ conv: string }>("channel", { name });
    made.channel = { conv, name };
  }
  for (const who of ["owner", "member"] as const) await expect(sidebarRow(who, made.channel.conv)).toHaveCount(1);
  return made.channel;
}

/* The seed's open channel #general, which both people are in. */
async function general(): Promise<string> {
  if (!made.general) {
    const row = page("owner").getByRole("list", { name: "Channels" }).getByRole("button", { name: /^#?\s*general$/ });
    made.general = (await row.getAttribute("data-conv"))!;
    expect(made.general).toBeTruthy();
  }
  return made.general;
}

/* A supervisor session on the owner's machine (no model runs) offered in the private channel, and its update
   posted there. */
async function session(): Promise<{ root: string; tag: string; address: string; goal: string }> {
  if (!made.session) {
    const { conv } = await channel();
    const goal = `Cache the search index ${tag()}`;
    made.session = { ...(await drive<{ root: string; tag: string; address: string }>("local-session", { conv, goal })), goal };
  }
  return made.session;
}

async function update(): Promise<string> {
  if (!made.update) {
    const { conv } = await channel();
    const { root } = await session();
    const words = `cache warmed on staging ${tag()}`;
    await drive("supervisor-post", { root, conv, text: words });
    made.update = words;
  }
  return made.update;
}

/* Register an outside agent in Settings › Organization › Outside agents, as the owner (an admin): its
   token, shown once. Outside agents must be on. */
async function register(p: Page, name: string, opts: { callback?: string; conv: string; channelName: string }): Promise<string> {
  const agents = p.getByTestId("outside-agents");
  await agents.getByRole("button", { name: "Register an agent" }).click();
  const form = agents.locator("form");
  await form.getByLabel("Name").fill(name);
  if (opts.callback) await form.getByLabel("Callback address (optional)").fill(opts.callback);
  await form.getByLabel("Chat in the channels below").check();
  await form.getByLabel(`#${opts.channelName}`, { exact: true }).check();
  await form.getByLabel("Send work requests").check();
  await form.getByRole("combobox", { name: "Library" }).selectOption("propose");
  await form.getByRole("combobox", { name: "Rules" }).selectOption("read");
  await form.getByRole("button", { name: "Register" }).click();
  const shown = agents.getByTestId("agent-token");
  await expect(shown).toContainText(name);
  const token = (await shown.locator("code").textContent())!.trim();
  expect(token.length).toBeGreaterThan(10);
  await shown.getByRole("button", { name: "Done" }).click();
  await expect(shown).toHaveCount(0);
  return token;
}

test.describe.configure({ mode: "default" });

test.beforeAll(async ({ browser }) => {
  await resetSettings();
  people.owner = await open(browser, "owner");
  people.member = await open(browser, "member");
});

test.afterAll(async () => {
  for (const who of ["owner", "member"] as const) await people[who]?.context.close();
});

/* The member's create form, opened from the sidebar. */
async function createForm(member: Page): Promise<Locator> {
  await leaveSettings(member);
  await sidebar(member).getByRole("button", { name: "Create a channel" }).click();
  const form = member.getByTestId("create-channel");
  await expect(form.getByRole("radio", { name: /Open/ })).toBeVisible();
  return form;
}

test("UC-34 [org-settings, channel-policy] the owner, behind their name, limits channels to admins and turns private channels off with Save, kept after a reload; the member has no Organization settings and creating a channel is refused", async () => {
  const owner = page("owner"), member = page("member");
  try {
    await settings(owner, "Organization");
    await orgSet(owner, "create_channels", "Who creates channels", "Admins only");
    await orgSet(owner, "private_channels", "Private channels", "Off");
    // Saved, not only drawn: the owner's screen opened again shows them.
    await owner.reload();
    await ready(owner);
    await settings(owner, "Organization");
    await expect(owner.getByTestId("org-setting-create_channels")).toContainText("Admins only");
    await expect(owner.getByTestId("org-setting-private_channels")).toContainText("Off");

    // The member is no admin: Settings has no Organization for them.
    await settings(member, "Notifications");
    await expect(sidebar(member).getByRole("tablist", { name: "Settings" }).getByRole("tab", { name: "Organization" })).toHaveCount(0);

    // The member creates an open channel: refused in the form, and no such channel on either sidebar.
    const form = await createForm(member);
    const name = `not-allowed-${tag()}`;
    await form.getByPlaceholder("e.g. search").fill(name);
    await form.getByRole("button", { name: "Create" }).click();
    await expect(form.getByRole("alert")).toBeVisible();
    await form.getByRole("button", { name: "Cancel" }).click();
    for (const who of ["member", "owner"] as const) {
      await expect(page(who).getByRole("list", { name: "Channels" }).getByRole("button", { name: new RegExp(name) })).toHaveCount(0);
    }

    // Back to Everyone and On, from the same rows.
    await orgSet(owner, "create_channels", "Who creates channels", "Everyone");
    await orgSet(owner, "private_channels", "Private channels", "On");
  } finally {
    await resetSettings();
  }
});

test("UC-34 [org-settings, channel-policy] with private channels switched off by the owner, the member's create form offers no Private", async () => {
  const owner = page("owner"), member = page("member");
  try {
    await settings(owner, "Organization");
    await orgSet(owner, "private_channels", "Private channels", "Off");
    // The member's screen opened again, as a person comes back to it.
    await member.reload();
    await ready(member);
    const form = await createForm(member);
    await expect(form.getByRole("radio", { name: /Private/ })).toHaveCount(0);
    await form.getByRole("button", { name: "Cancel" }).click();
  } finally {
    await resetSettings();
  }
});

test("UC-33 [notifications, sidebar] the sidebar has the Settings gear, which opens Notifications", async () => {
  // The mock-up's sidebar foot: the person's name, then a gear titled Settings that opens Notifications.
  const member = page("member");
  await leaveSettings(member);
  const gear = sidebar(member).getByRole("button", { name: "Settings", exact: true });
  await expect(gear).toBeVisible();
  await gear.click();
  await expect(member.getByTestId("notifications")).toBeVisible();
});

test("UC-33 [notifications] Notifications: the member chooses Nothing and mutes a channel, both kept after a reload; the followed threads' empty state says so; Everything again", async () => {
  const member = page("member");
  const { conv, name } = await channel();
  await leaveSettings(member);
  await settings(member, "Notifications");
  const pane = member.getByTestId("notifications");
  await expect(pane).toHaveAttribute("data-state", "on");

  // Pause, the level, supervisors' messages, muted conversations and followed threads, as the mock-up lists.
  for (const part of ["notify-pause", "notify-level", "notify-told", "notify-mute", "notify-threads"]) await expect(pane.getByTestId(part)).toBeVisible();
  await expect(pane.getByTestId("notify-threads").locator("li")).toHaveCount(0);

  // The choices show what the daemon saved, so each is clicked and then read back (not check(), which
  // wants the box changed the moment it is clicked).
  const level = pane.getByRole("radiogroup", { name: "Notify me about" });
  await level.getByRole("radio", { name: /^Nothing/ }).click();
  await expect(level.getByRole("radio", { name: /^Nothing/ })).toBeChecked();
  const muted = pane.getByTestId("notify-mute").locator(`input[data-conv="${conv}"]`);
  await expect(pane.getByTestId("notify-mute")).toContainText(`#${name}`);
  await muted.click();
  await expect(muted).toBeChecked();

  // Kept: on the server and the daemon, not only on this screen.
  await member.reload();
  await ready(member);
  await expect(sidebarRow("member", conv)).toHaveAttribute("data-muted", "true");
  await settings(member, "Notifications");
  await expect(level.getByRole("radio", { name: /^Nothing/ })).toBeChecked();
  await expect(muted).toBeChecked();

  // A second click undoes each.
  await muted.click();
  await expect(muted).not.toBeChecked();
  await level.getByRole("radio", { name: /^Everything for you/ }).click();
  await expect(level.getByRole("radio", { name: /^Everything for you/ })).toBeChecked();
  await leaveSettings(member);
  await expect(sidebarRow("member", conv)).not.toHaveAttribute("data-muted", "true");
});

test("UC-60 [sidebar] the owner's message bolds the channel on the member's sidebar, an @mention adds a number, and opening the channel clears both", async () => {
  const { conv } = await channel();
  const owner = page("owner"), member = page("member");
  await leaveSettings(owner);       // the UC-34 steps leave the owner in Settings › Organization
  await sidebar(member).getByRole("button", { name: "Inbox" }).click();
  const row = sidebarRow("member", conv);
  await expect(row).toHaveAttribute("data-mark", "none");

  await sidebarRow("owner", conv).click();
  await send(owner, `the build is green ${tag()}`);
  await expect(row).toHaveAttribute("data-mark", "unread");
  await expect(row.getByTestId("conv-count")).toHaveCount(0);

  const words = `please look at the warm-up ${tag()}`;
  await mention(owner, await handleOf("member"), words);
  await expect(row).toHaveAttribute("data-mark", "mention");
  await expect(row.getByTestId("conv-count")).toHaveText("1");

  await row.click();
  await expect(messageRow(member, words)).toHaveCount(1);
  await expect(row).toHaveAttribute("data-mark", "none");
  await expect(row.getByTestId("conv-count")).toHaveCount(0);
  // The owner's own sidebar never marks what the owner wrote.
  await expect(sidebarRow("owner", conv)).toHaveAttribute("data-mark", "none");
});

test("UC-61, UC-60 [channel, sidebar] the member mutes the channel from its header: the owner's message leaves no mark, the owner's @mention still shows; Unmute", async () => {
  const { conv } = await channel();
  const owner = page("owner"), member = page("member");
  await sidebarRow("member", conv).click();
  const toggle = member.getByTestId("channel-header").getByTestId("mute-toggle");
  await expect(toggle).toHaveAttribute("data-state", "on");
  await toggle.click();
  await expect(toggle).toHaveAttribute("data-state", "muted");
  await sidebar(member).getByRole("button", { name: "Inbox" }).click();
  const row = sidebarRow("member", conv);
  await expect(row).toHaveAttribute("data-muted", "true");

  // Muted: a plain message leaves the name as it was.
  await sidebarRow("owner", conv).click();
  const plain = `nothing for you here ${tag()}`;
  await send(owner, plain);
  // The owner's screen: muting is the member's own, so the owner's header still offers Mute.
  await expect(owner.getByTestId("channel-header").getByTestId("mute-toggle")).toHaveAttribute("data-state", "on");
  // Wait until the member's device has the message (its Inbox and marks read it) before reading the mark.
  await expect.poll(async () => {
    const got = await daemon("member", `/chat/conversations/${conv}/messages`);
    return ((got.body.messages as { text?: string }[] | undefined) ?? []).some((m) => m.text === plain);
  }).toBe(true);
  await expect(row).toHaveAttribute("data-mark", "none");

  // A direct mention still shows on the muted channel.
  const words = `muted but mentioned ${tag()}`;
  await mention(owner, await handleOf("member"), words);
  await expect(row).toHaveAttribute("data-mark", "mention");
  await expect(row.getByTestId("conv-count")).toHaveText("1");

  // Unmute, from the header: the second click.
  await row.click();
  await expect(messageRow(member, words)).toHaveCount(1);
  await toggle.click();
  await expect(toggle).toHaveAttribute("data-state", "on");
  await expect(row).not.toHaveAttribute("data-muted", "true");
});

test("UC-62 [notifications, sidebar] the member pauses notifications; the owner's @mention still marks the channel and raises the Inbox number; Resume now ends the pause", async () => {
  const { conv } = await channel();
  const owner = page("owner"), member = page("member");
  await leaveSettings(member);
  await settings(member, "Notifications");
  const state = member.getByTestId("pause-state");
  await expect(state).toHaveAttribute("data-state", "on");
  await state.getByRole("button", { name: "For an hour" }).click();
  await expect(state).toHaveAttribute("data-state", "paused");
  await leaveSettings(member);

  const before = Number((await inboxBadge(member).textContent().catch(() => "0")) || 0);
  await sidebarRow("owner", conv).click();
  const words = `while you are paused ${tag()}`;
  await mention(owner, await handleOf("member"), words);
  const row = sidebarRow("member", conv);
  await expect(row).toHaveAttribute("data-mark", "mention");
  await expect(inboxBadge(member)).toHaveText(String(before + 1));
  await expect(member.locator('[data-testid="chat-row"][data-kind="chat_mention"]').filter({ hasText: words })).toHaveCount(1);

  // Kept after a reload, then ended.
  await member.reload();
  await ready(member);
  await settings(member, "Notifications");
  await expect(state).toHaveAttribute("data-state", "paused");
  await state.getByRole("button", { name: "Resume now" }).click();
  await expect(state).toHaveAttribute("data-state", "on");
  await leaveSettings(member);
  await row.click();
  await expect(messageRow(member, words)).toHaveCount(1);
});

test("UC-62 [notifications, sidebar] while notifications are paused, a Paused marker shows beside the member's name", async () => {
  // The mock-up's sidebar foot: "A “Paused” marker shows beside your name" while Pause is on.
  const member = page("member");
  await leaveSettings(member);
  await settings(member, "Notifications");
  const state = member.getByTestId("pause-state");
  await state.getByRole("button", { name: "For an hour" }).click();
  await expect(state).toHaveAttribute("data-state", "paused");
  try {
    await expect(sidebar(member).getByText("Paused", { exact: true })).toBeVisible();
  } finally {
    await state.getByRole("button", { name: "Resume now" }).click();
    await expect(state).toHaveAttribute("data-state", "on");
    await leaveSettings(member);
  }
});

/* Slack's sign-in, in the browser at the address the server gave: brindle's confirmation page, Continue to
   Slack, and Slack sending the browser back to the server's callback with a code, as the fake workspace
   accepts it. `callback` is that callback. brindle's public address (https://brindle.local) is no real host
   here, so the local server answers it. */
async function slackSignIn(p: Page, click: () => Promise<void>, callback: string, code: string) {
  const { base } = await drive<{ base: string }>("slack");
  const context = p.context();
  const site = "https://brindle.local";
  const goto = (to: string) => ({ status: 200, contentType: "text/html",
    // A page that sends the browser on (WebKit's route cannot answer a redirect).
    body: `<!doctype html><script>location.replace(${JSON.stringify(to)})</script>` });
  await context.route(`${site}/**`, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const headers = await request.allHeaders();
    // WebKit sends an intercepted request without the browser's cookies for the address: add them.
    const jar = await context.cookies(request.url());
    if (jar.length) headers.cookie = jar.map((c) => `${c.name}=${c.value}`).join("; ");
    const answer = await route.fetch({ url: base + url.pathname.split("/api/brindle/v1")[1] + url.search,
      headers, maxRedirects: 0 });
    if (answer.status() !== 303) return route.fulfill({ response: answer });
    // The attempt's cookie, kept for brindle's public address as a browser keeps it.
    const [pair, ...attributes] = answer.headers()["set-cookie"].split(";").map((part) => part.trim());
    const path = attributes.find((a) => a.toLowerCase().startsWith("path="))?.slice(5) ?? "/";
    const [name, ...value] = pair.split("=");
    await context.addCookies([{ name, value: value.join("="), domain: url.hostname, path, secure: true,
      httpOnly: true, sameSite: "Lax" }]);
    return route.fulfill(goto(answer.headers()["location"]));
  });
  await context.route("https://slack.com/**", (route) => {
    const state = new URL(route.request().url()).searchParams.get("state") ?? "";
    return route.fulfill(goto(`${site}/api/brindle/v1${callback}?${new URLSearchParams({ code, state })}`));
  });
  try {
    const popup = context.waitForEvent("page");
    await click();
    const tab = await popup;
    await tab.getByRole("button", { name: "Continue to Slack" }).click();
    await expect.poll(() => tab.url()).toContain(callback);
    await tab.waitForLoadState();
    await tab.close();
  } finally {
    await context.unroute("https://slack.com/**");
    await context.unroute(`${site}/**`);
  }
}

const SLACK_CHANNEL = "C0JOURNEY";

test("UC-64 [slack] the owner connects Slack from its card in Settings, links #general to a Slack channel, and the member links their own Slack account; the member has no Connect", async () => {
  const owner = page("owner"), member = page("member");
  const conv = await general();
  await settings(owner, "General");
  const card = owner.getByTestId("slack-card");
  await expect(card).toHaveAttribute("data-connected", "false");
  await slackSignIn(owner, () => card.getByRole("button", { name: "Connect Slack…" }).click(), "/chat/slack/oauth/callback", "e2e-install");
  await card.getByRole("button", { name: "Check again" }).click();
  await expect(card).toHaveAttribute("data-connected", "true");
  const { team_name } = await drive<{ team_name: string }>("slack");
  await expect(card).toContainText(team_name);

  // A link per channel: #general to the Slack channel.
  const links = card.getByRole("group", { name: "Channels linked to Slack" });
  await links.getByRole("combobox", { name: "Channel to link" }).selectOption(conv);
  await links.getByRole("textbox", { name: "Slack channel ID" }).fill(SLACK_CHANNEL);
  await links.getByRole("button", { name: "Link" }).click();
  await expect(links.locator(`[data-slack-link="${conv}"]`)).toContainText(SLACK_CHANNEL);

  // The member's card: no Connect (an admin's), and their own Slack account to link.
  await settings(member, "General");
  const theirs = member.getByTestId("slack-card");
  await expect(theirs).toHaveAttribute("data-connected", "true");
  await expect(theirs.getByRole("button", { name: /Connect Slack|Reconnect/ })).toHaveCount(0);
  const me = theirs.getByTestId("slack-me");
  await expect(me).toHaveAttribute("data-linked", "false");
  const { user_code } = await drive<{ user_code: string }>("slack");
  await slackSignIn(member, () => me.getByRole("button", { name: "Link my Slack account…" }).click(), "/chat/slack/users/callback", user_code);
  await theirs.getByRole("button", { name: "Check again" }).click();
  await expect(me).toHaveAttribute("data-linked", "true");
  await leaveSettings(member);
  await leaveSettings(owner);
});

test("UC-63 [slack] #general shows the Slack mark and its pop-up on both screens; a message written in Slack shows under the member's name tagged via Slack; unlinking clears the mark on the member's screen", async () => {
  const owner = page("owner"), member = page("member");
  const conv = await general();
  for (const who of ["owner", "member"] as const) {
    await sidebarRow(who, conv).click();
    const mark = page(who).getByTestId("channel-header").getByTestId("slack-mark");
    await expect(mark).toBeVisible();
    await mark.click();
    const pop = page(who).getByTestId("slack-pop");
    await expect(pop).toBeVisible();
    await pop.getByRole("button", { name: "Close" }).click();
    await expect(pop).toHaveCount(0);
  }

  // Written in Slack by the member's linked Slack user: on the owner's screen, under the member's name, tagged.
  const words = `from slack ${tag()}`;
  await drive("slack-message", { channel: SLACK_CHANNEL, text: words });
  const row = messageRow(owner, words);
  await expect(row.getByTestId("via-slack")).toBeVisible();
  await expect(row).toContainText(await handleOf("member"));
  // What the owner writes here is not tagged.
  const here = `written here ${tag()}`;
  await send(owner, here);
  await expect(messageRow(owner, here).getByTestId("via-slack")).toHaveCount(0);

  // Unlinking, from the owner's card: the member's header loses the mark.
  await settings(owner, "General");
  const link = owner.getByTestId("slack-card").locator(`[data-slack-link="${conv}"]`);
  await link.getByRole("button", { name: "Unlink…" }).click();
  await link.getByRole("button", { name: "Unlink", exact: true }).click();
  await expect(owner.getByTestId("slack-card").locator(`[data-slack-link="${conv}"]`)).toHaveCount(0);
  await expect(member.getByTestId("channel-header").getByTestId("slack-mark")).toHaveCount(0);
  await leaveSettings(owner);
});

test("UC-64 [slack] disconnecting Slack from the card asks first, then leaves it Not connected with Connect offered again", async () => {
  const owner = page("owner");
  await settings(owner, "General");
  const card = owner.getByTestId("slack-card");
  if ((await card.getAttribute("data-connected")) !== "true") {
    await slackSignIn(owner, () => card.getByRole("button", { name: "Connect Slack…" }).click(), "/chat/slack/oauth/callback", "e2e-install");
    await card.getByRole("button", { name: "Check again" }).click();
    await expect(card).toHaveAttribute("data-connected", "true");
  }
  await card.getByRole("button", { name: "Disconnect", exact: true }).click();
  const ask = card.getByRole("group", { name: "Disconnect Slack" });
  // Cancel leaves it connected; the second time, Disconnect Slack.
  await ask.getByRole("button", { name: "Cancel" }).click();
  await expect(card).toHaveAttribute("data-connected", "true");
  await card.getByRole("button", { name: "Disconnect", exact: true }).click();
  await ask.getByRole("button", { name: "Disconnect Slack" }).click();
  await expect(card).toHaveAttribute("data-connected", "false");
  await expect(card.getByRole("button", { name: "Connect Slack…" })).toBeVisible();
  await leaveSettings(owner);
});

test("UC-68, UC-81, UC-34 [org-settings] the owner turns Outside agents on and registers planner-bot with a callback and ci-bot without one; each row shows its grants, the token shown once", async () => {
  const owner = page("owner");
  const { conv, name } = await channel();
  try {
    await settings(owner, "Organization");
    const agents = owner.getByTestId("outside-agents");
    await orgSet(owner, "outside_agents", "Outside agents", "On");
    await expect(agents.getByText("No outside agents yet.")).toBeVisible();
    // An agent needs a name: Register waits for one.
    await agents.getByRole("button", { name: "Register an agent" }).click();
    await expect(agents.locator("form").getByRole("button", { name: "Register" })).toBeDisabled();
    await agents.locator("form").getByRole("button", { name: "Cancel" }).click();

    const planner = `planner-bot-${tag()}`;
    made.agent = { name: planner, token: await register(owner, planner, { callback: "https://agents.example.invalid/hook", conv, channelName: name }) };
    const ci = `ci-bot-${tag()}`;
    await register(owner, ci, { conv, channelName: name });

    const row = (n: string) => agents.getByTestId("outside-agent").filter({ hasText: n });
    for (const n of [planner, ci]) {
      await expect(row(n).getByTestId("agent-grants")).toHaveText("chat in 1 channel · Library read and propose · Rules read · Learnings none · work requests");
    }
    // Shown once: after a reload the rows are there, the token is not.
    await owner.reload();
    await ready(owner);
    await settings(owner, "Organization");
    await expect(row(planner)).toHaveCount(1);
    await expect(agents.getByTestId("agent-token")).toHaveCount(0);
  } finally {
    await drive("settings", { ...SEED_SETTINGS, outside_agents: true });
  }
});

test("UC-91 [org-settings, inbox] with Agent work requests off an outside agent's request is refused and nothing reaches the member's Inbox; the owner turns it on and the next request arrives", async () => {
  const owner = page("owner"), member = page("member");
  const { conv, name } = await channel();
  try {
    await drive("settings", { ...SEED_SETTINGS, outside_agents: true });
    await settings(owner, "Organization");
    if (!made.agent) {
      const planner = `planner-bot-${tag()}`;
      made.agent = { name: planner, token: await register(owner, planner, { conv, channelName: name }) };
    }
    await expect(owner.getByTestId("org-setting-agent_work_requests")).toContainText("Off");

    const refused = `Refused request ${tag()}`;
    const off = await drive<{ status: number }>("agent-request", { token: made.agent.token, conv, title: refused });
    expect(off.status).toBe(403);

    await orgSet(owner, "agent_work_requests", "Agent work requests", "On");
    const asked = `Add a changelog entry ${tag()}`;
    const on = await drive<{ status: number; body: unknown }>("agent-request", { token: made.agent.token, conv, title: asked });
    expect(on.status, JSON.stringify(on.body)).toBe(200);

    // The member's Inbox: the request that came after the switch, and not the refused one.
    await leaveSettings(member);
    await sidebar(member).getByRole("button", { name: "Inbox" }).click();
    const requests = member.locator('[data-testid="chat-row"][data-kind="chat_work_request"]');
    await expect(requests.filter({ hasText: asked })).toHaveCount(1);
    await expect(requests.filter({ hasText: refused })).toHaveCount(0);
  } finally {
    await resetSettings();
  }
});

test("UC-71 [channel] a supervisor's update shows its chip with tag, owner and goal on the member's screen and on the owner's", async () => {
  const { conv } = await channel();
  const s = await session();
  const words = await update();
  const owner = await handleOf("owner");
  // What the member's daemon holds for the message (who sent it, as which session): the evidence when the
  // chip is missing.
  const held = ((await daemon("member", `/chat/conversations/${conv}/messages`)).body.messages as Record<string, unknown>[] | undefined ?? [])
    .find((m) => m.text === words);
  const sent = JSON.stringify({ by: held?.by, session: held?.session });
  for (const who of ["member", "owner"] as const) {
    // An earlier step may leave a screen in Settings, where the sidebar lists no conversation.
    await leaveSettings(page(who));
    await sidebarRow(who, conv).click();
    await expect(messageRow(page(who), words)).toHaveCount(1);
    const chip = messageRow(page(who), words).getByTestId("supervisor-chip");
    await expect(chip, `the chip on ${who}'s screen; the daemon holds ${sent}`).toContainText(s.tag);
    await expect(chip).toContainText(`@${owner}`);
    await expect(chip).toContainText(s.goal);
  }
  // A person's own message has no chip.
  const said = `a person writes ${tag()}`;
  await send(page("owner"), said);
  await expect(messageRow(page("member"), said).getByTestId("supervisor-chip")).toHaveCount(0);
});

test("UC-71 [channel] a person's name on a message opens the person card, with their handle and Message", async () => {
  const { conv } = await channel();
  const owner = page("owner"), member = page("member");
  await sidebarRow("owner", conv).click();
  const said = `who wrote this ${tag()}`;
  await send(owner, said);
  const handle = await handleOf("owner");
  await sidebarRow("member", conv).click();
  const row = messageRow(member, said);
  // The mock-up: the name is a button; it opens a card with the person's name, @handle and Message.
  const name = row.getByRole("button", { name: new RegExp(handle, "i") }).first();
  await expect(name).toBeVisible();
  await name.click();
  const card = member.getByRole("dialog").filter({ hasText: `@${handle}` });
  await expect(card).toBeVisible();
  await expect(card.getByRole("button", { name: "Message" })).toBeVisible();
});

/* The owner's session in the sidebar's Sessions list, selected: its context shows below the chat groups. */
async function selectSession(root: string) {
  const owner = page("owner");
  const entry = sidebar(owner).getByTestId(`tree-session-${root}`);
  await expect(entry).toBeVisible();
  await entry.getByTestId("session-title").click();
  return owner.getByTestId("chat-tag");
}

test("UC-30 [session-tag] the session's tag shows in the sidebar's Sessions list before it is renamed", async () => {
  const s = await session();
  const chatTag = await selectSession(s.root);
  // The mock-up's tag dialog starts from the current tag; the context names it.
  await expect(chatTag.getByRole("button", { name: "Rename chat tag" })).toContainText(s.tag);
});

test("UC-30 [session-tag] the owner renames the session's tag from the sidebar's Sessions list; the member's Active work shows the new one and the member's earlier Tell keeps the old", async () => {
  const { conv } = await channel();
  const s = await session();
  const owner = await handleOf("owner");
  const member = page("member");

  // Before the rename: the member tells the session something, a message that names it @owner.<tag>.
  await leaveSettings(member);
  await sidebarRow("member", conv).click();
  await member.getByTestId("active-work-toggle").click();
  const work = member.locator(`[data-testid="work-row"][data-session="${s.root}"]`);
  await expect(work.getByTestId("work-open")).toHaveText(`${owner}.${s.tag}`);
  await work.getByTestId("work-tell").click();
  const sheet = member.getByTestId("tell-sheet");
  const note = `the index moved to v2 ${tag()}`;
  await sheet.getByRole("textbox").fill(note);
  await sheet.getByTestId("tell-send").click();
  await expect(sheet).toHaveCount(0);
  await expect(messageRow(member, note)).toContainText(`${owner}.${s.tag}`);

  await leaveSettings(page("owner"));
  const chatTag = await selectSession(s.root);
  await chatTag.getByRole("button", { name: "Rename chat tag" }).click();
  const input = chatTag.getByRole("textbox", { name: "Chat tag" });
  // Not a tag: refused in place, and the field stays.
  await input.fill("Not A Tag!");
  await input.press("Enter");
  await expect(chatTag.getByRole("alert")).toBeVisible();
  const next = `idx${tag().slice(0, 4)}`;
  await input.fill(next);
  await input.press("Enter");
  await expect(chatTag).toHaveAttribute("data-state", "shown");
  await expect(chatTag.getByRole("button", { name: "Rename chat tag" })).toContainText(next);

  // The member's screen: Active work names the session by its new tag; the Tell sent before keeps the old,
  // on the member's screen and on the owner's. Active work is read when it opens, and again with Refresh.
  await member.getByTestId("active-work").getByRole("button", { name: "Refresh" }).click();
  await expect(work.getByTestId("work-open")).toHaveText(`${owner}.${next}`);
  for (const who of ["member", "owner"] as const) {
    if (who === "owner") {
      await leaveSettings(page("owner"));
      await sidebarRow("owner", conv).click();
    }
    await expect(messageRow(page(who), note)).toContainText(`${owner}.${s.tag}`);
    await expect(messageRow(page(who), note)).not.toContainText(`${owner}.${next}`);
  }
  await member.getByRole("button", { name: "Close Active work" }).click();
  made.session = { ...s, tag: next };
});

test("UC-92 [org-settings] the owner switches Team chat off: the member's sidebar loses Channels and Direct messages and the member's daemon refuses chat; switched on again, they come back", async () => {
  const { conv } = await channel();
  const owner = page("owner"), member = page("member");
  try {
    await sidebar(member).getByRole("button", { name: "Inbox" }).click();
    await expect(member.getByTestId("chat-groups")).toBeVisible();
    await settings(owner, "Organization");
    await orgSet(owner, "team_chat", "Team chat", "Off");

    // The member's screen: no chat groups, no conversation row.
    await expect(member.getByTestId("chat-groups")).toHaveCount(0);
    await expect(member.locator("button[data-conv]")).toHaveCount(0);
    // The member's daemon: its chat routes refuse.
    await expect.poll(async () => (await daemon("member", `/chat/conversations/${conv}/messages`)).status).toBe(403);
    expect(((await daemon("member", `/chat/conversations/${conv}/messages`)).body.error as { code?: string } | undefined)?.code).toBe("chat_off");

    // On again, from the same row: the groups and the channel come back on the member's screen.
    await orgSet(owner, "team_chat", "Team chat", "On");
    await expect(member.getByTestId("chat-groups")).toBeVisible();
    await expect(sidebarRow("member", conv)).toHaveCount(1);
  } finally {
    await resetSettings();
  }
});
