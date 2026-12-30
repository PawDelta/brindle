/* The twelve journeys (the Agents plan's table), once: e2e/agents-journeys.e2e.ts
   drives them in real browsers and src/test/agentsJourneys.test.tsx in jsdom. Each
   runs over preview.html's fake daemon replaying what the engine recorded
   (tests/test_agents_redesign_integration.py). */

/* What a journey does to the page, and what it expects there. Each expectation waits for itself. */
export interface Page {
  count(css: string, n: number): Promise<void>;
  attr(css: string, name: string, value: string | RegExp): Promise<void>;
  text(css: string, value: string | RegExp): Promise<void>;
  click(css: string): Promise<void>;
  /* The button of that name, inside `within`. */
  press(name: string, within?: string): Promise<void>;
  select(css: string, value: string): Promise<void>;
  reload(): Promise<void>;
  /* The engine moves on by itself (FakeDaemon.advance). */
  advance(): Promise<void>;
  /* The window comes back to the front, so usage is read again. */
  refocus(): Promise<void>;
  /* Hovering shows `shows`. */
  hover(css: string, shows: string): Promise<void>;
  /* `parts` share one line of `row`, none cut off, in a sidebar 328px wide. */
  oneLine(row: string, parts: string[]): Promise<void>;
  /* Types `value` into a field, or swaps `from` for `to` in what it holds. */
  fill(css: string, value: string): Promise<void>;
  edit(css: string, from: string, to: string): Promise<void>;
  value(css: string, value: string | RegExp): Promise<void>;
  /* The person leaves a field (focusing it first, if they aren't in it). */
  blur(css: string): Promise<void>;
  /* Whether the button of that name, inside `within`, can be pressed. */
  enabled(name: string, within: string, is: boolean): Promise<void>;
}

export interface Journey {
  name: string;
  open: "agents" | "inbox" | "session";
  scenario: string;
  transcript: string;
  /* The themes a browser runs it in (dark alone when unset). */
  themes?: ("dark" | "light")[];
  run(page: Page): Promise<void>;
}

const SIZES = ["light", "medium", "heavy", "advanced"];
const PRICING = "https://getbrindle.io/pricing/";

const id = (name: string) => `[data-testid="${name}"]`;
const row = (size: string) => id(`size-${size}`);
const pick = (size: string) => `${row(size)} [data-pick]`;
const rule = (size: string) => `${row(size)} [data-rule]`;
const provider = (name: string) => `${id("tokens")} li[data-provider="${name}"]`;
const sessionRow = (root: string) => `[data-row="session:${root}"]`;
const SWITCH = id("token-saving");
const ISSUE = `${id("issue")}[data-issue="reviewer"]`;
const OFFER = id("provider-switch");

/* J1's checks: each size and reviews name a model and why, and nothing needs the person. */
async function everySizeHasAModel(page: Page, ruled: string[] = []) {
  for (const size of [...SIZES, "reviewer"]) {
    await page.attr(pick(size), "data-pick", /./);
    await page.attr(pick(size), "data-source", ruled.includes(size) ? "rule" : "table");
  }
  await page.attr(`${row("medium")} [data-fallback]`, "data-fallback", /./);
  await page.count(id("issue"), 0);
}

async function openAgents(page: Page) {
  await page.click(id("profile-pill"));
  await page.press("Agents", '[role="tablist"][aria-label="Settings"]');
}

/* The agent drawer's fields, and the file the recordings import. */
const DRAWER = id("agent-drawer");
const NAME = `${DRAWER} input[placeholder="frontend-developer"]`;
const DESCRIPTION = `${DRAWER} input:not([type])`;
const INSTRUCTIONS = `${DRAWER} textarea:not([aria-label])`;
const MARKDOWN = `${DRAWER} textarea[aria-label="Agent definition in Markdown"]`;
const FILE = id("markdown");
const SAVED = id("agent-saved");
const REVIEW = id("review");
const suggestion = (category: string) => `${DRAWER} [data-suggestion="${category}"]`;
const AGENT_FILE = "---\nname: release-notes\nextends: developer\ndescription: Writes release notes\nmodel: sonnet\n---\nSummarize what changed.";

const editAgent = (page: Page, name: string) => page.press(`Edit ${name}`, id(`agent-${name}`));

/* A new agent from the Markdown file, saved. */
async function importAgent(page: Page) {
  await page.click("[data-new-agent]");
  await page.click(`${FILE} summary`);
  await page.fill(MARKDOWN, AGENT_FILE);
  await page.press("Apply to draft", DRAWER);
  await page.attr(FILE, "data-state", "applied");
  await page.press("Create", DRAWER);
  await page.attr(SAVED, "data-state", "pass");
}

export const JOURNEYS: Journey[] = [
  {
    name: "J1 a new free user sees who will do the work",
    open: "agents",
    scenario: "new-user",
    transcript: "J1",
    async run(page) {
      await everySizeHasAModel(page);
      await page.count(id("migration"), 0);
      await page.attr(id("plan"), "data-state", "off");
      await page.text(id("plan"), "Free");
      await page.count(`${id("plan")} a[href="${PRICING}"]`, 1);
    },
  },
  {
    name: "J1 an upgraded user keeps their pins and dismisses What's changed",
    open: "agents",
    scenario: "upgrade",
    transcript: "J1-upgrade",
    async run(page) {
      const pinned = `${id("agent-reviewer")} [data-pin]`;
      await page.count(id("migration"), 1);
      await everySizeHasAModel(page, ["medium"]);
      await page.count(pinned, 1);
      await page.press("Dismiss", id("migration"));
      await page.count(id("migration"), 0);
      await page.count(pinned, 1);
      await page.press("Undo", id("saved"));
      await page.count(id("migration"), 1);
    },
  },
  {
    name: "J2 a rule is added and undone",
    open: "agents",
    scenario: "plan-pro",
    transcript: "J2",
    async run(page) {
      await page.attr(pick("medium"), "data-pick", "dev.gpt");
      await page.press("Add rule for Medium");
      await page.select('[aria-label="Primary model"]', "dev.claude-opus");
      await page.select('[aria-label="Backup model"]', "dev.gpt-sol");
      await page.press("Save", '[role="dialog"]');
      await page.attr(pick("medium"), "data-pick", "dev.claude-opus");
      await page.attr(pick("medium"), "data-source", "rule");
      await page.attr(rule("medium"), "data-rule", "always");
      await page.press("Undo", id("saved"));
      await page.attr(pick("medium"), "data-pick", "dev.gpt");
      await page.attr(rule("medium"), "data-rule", "none");
      await page.advance();
      await page.reload();
      await page.attr(pick("medium"), "data-pick", "dev.gpt");
      await page.attr(rule("medium"), "data-rule", "none");
    },
  },
  {
    name: "J3 the last model and a pinned one can't be avoided",
    open: "agents",
    scenario: "plan-pro",
    transcript: "J3",
    async run(page) {
      const box = (model: string) => `[data-avoid="${model}"] input`;
      await page.press("Add rule for Reviews");
      await page.count(`${box("review.gpt-luna")}:disabled`, 1);
      await page.count('[data-avoid="review.gpt-luna"] [data-reason="pinned"]', 1);
      await page.press("Cancel", '[role="dialog"]');

      await page.press("Add rule for Light");
      // In the order the recorded rule lists them.
      for (const model of ["claude-haiku","claude-opus", "claude-sonnet", "gpt-astra", "gpt-luna", "gpt-sol", "gpt-terra"]) {
        await page.click(box(`dev.${model}`));
      }
      await page.click(box("review.gpt-luna"));
      await page.count(`${box("dev.gpt")}:disabled`, 1);
      await page.count('[data-avoid="dev.gpt"] [data-reason="last"]', 1);
      await page.press("Save", '[role="dialog"]');
      await page.attr(rule("light"), "data-rule", "avoid");
      await page.attr(pick("light"), "data-pick", "dev.gpt");
    },
  },
  {
    name: "J4 models the account can't run are skipped, and come back",
    open: "agents",
    scenario: "codex-free",
    transcript: "J4",
    async run(page) {
      for (const size of SIZES) await page.attr(pick(size), "data-pick", /^dev\.claude/);
      // Each says why.
      await page.text(`${row("medium")} [data-skipped="dev.gpt-sol"]`, /·.*Codex/);
      await page.text(`${row("medium")} [data-skipped="dev.gemini"]`, /·\s*\S/);
      await page.attr(pick("reviewer"), "data-pick", /^review\.claude/);
      await page.advance();
      await page.press("← Sessions");
      await openAgents(page);
      await page.attr(pick("medium"), "data-pick", "dev.gpt");
      await page.attr(pick("reviewer"), "data-pick", "review.gpt-luna");
      await page.count(`${row("medium")} [data-skipped="dev.gpt-sol"]`, 0);
    },
  },
  {
    name: "J5 an unavailable model pin is cleared, restored and kept",
    open: "agents",
    scenario: "unavailable-reviewer",
    transcript: "J5",
    async run(page) {
      await page.attr(ISSUE, "data-kept", "false");
      await page.text(ISSUE, "Codex Free");
      await page.attr(pick("reviewer"), "data-pick", "review.claude-sonnet.high");
      await page.click(`${ISSUE} summary`);
      await page.click(`${ISSUE} [data-action="auto"]`);
      await page.attr('[role="status"][data-state]', "data-state", "resolved");
      await page.text('[role="status"][data-state]', "Claude");
      await page.count(ISSUE, 0);
      await page.press("Undo", '[role="status"][data-state="resolved"]');
      await page.attr(ISSUE, "data-kept", "false");
      await page.click(`${ISSUE} summary`);
      await page.click(`${ISSUE} [data-action="keep"]`);
      await page.attr('[role="status"][data-state]', "data-state", "acknowledged");
      await page.attr(ISSUE, "data-kept", "true");
      await page.press("← Sessions");
      await openAgents(page);
      await page.attr(ISSUE, "data-kept", "true");
      await page.click(`${ISSUE} summary`);
      await page.press("Review choices", ISSUE);
      await page.count(`${ISSUE} [data-action="auto"]`, 1);
    },
  },
  {
    name: "J6 work moves once a plan is at its limit",
    open: "agents",
    scenario: "usage-75",
    transcript: "J6",
    async run(page) {
      await page.attr(provider("claude"), "data-state", "shortfall");
      await page.attr(provider("claude"), "data-resets", /^\d/);
      // Forecast to run out, but no plan is at its limit: nothing is said or moved.
      for (const size of SIZES) await page.attr(pick(size), "data-source", "table");
      await page.count(id("quota"), 0);
      await page.advance();
      await page.press("← Sessions");
      await openAgents(page);
      await page.attr(id("quota"), "data-state", "saving");
      for (const size of ["heavy", "advanced"]) {
        await page.attr(pick(size), "data-pick", /^dev\.gpt/);
        await page.attr(pick(size), "data-source", "saving");
        await page.text(pick(size), "Saving quota");
      }
      await page.press("← Sessions");
      await page.click(sessionRow("session"));
      await page.attr(SWITCH, "data-state", "on");
    },
  },
  {
    name: "J7 token saving is off for one session until the reset",
    open: "session",
    scenario: "usage-75",
    transcript: "J7",
    async run(page) {
      // No plan is at its limit yet: no switch.
      await page.count(id("session-bar"), 1);
      await page.count(SWITCH, 0);
      await page.advance();
      await openAgents(page);
      await page.attr(id("quota"), "data-state", "saving");
      await page.press("← Sessions");
      await page.attr(SWITCH, "data-state", "on");
      await page.click(id("session-usage"));   // the switches live in the usage meter's menu
      await page.click(SWITCH);
      await page.attr(SWITCH, "data-state", "off");

      await openAgents(page);
      await page.attr(provider("claude"), "data-state", "shortfall");
      await page.press("← Sessions");
      await page.attr(SWITCH, "data-state", "off");

      await page.click(sessionRow("other"));
      await page.attr(SWITCH, "data-state", "on");
      await page.click(sessionRow("session"));
      await page.attr(SWITCH, "data-state", "off");

      // Paused, the bar offers Continue.
      const resume = `${id("session-bar")} [data-session-start="session"]`;
      await page.press("Pause", id("session-bar"));
      await page.count(resume, 1);
      await page.attr(SWITCH, "data-state", "off");
      await page.click(resume);
      await page.count(resume, 0);
      await page.attr(SWITCH, "data-state", "off");
      await page.refocus();
      await page.attr(SWITCH, "data-state", "off");

      // A newer reading of the same week: still off.
      await page.advance();
      await openAgents(page);
      await page.attr(provider("claude"), "data-state", "shortfall");
      await page.press("← Sessions");
      await page.attr(SWITCH, "data-state", "off");

      // A day into the fresh week: nothing is short, so the switch goes.
      await page.advance();
      await openAgents(page);
      await page.attr(provider("claude"), "data-state", "on_track");
      await page.press("← Sessions");
      await page.count(id("session-bar"), 1);
      await page.count(SWITCH, 0);
    },
  },
  {
    name: "J8 the supervisor is asked, then handed off",
    open: "inbox",
    scenario: "usage-75",
    transcript: "J8",
    async run(page) {
      const inbox = id("inbox-row");
      const offer = `${inbox}[data-kind="provider_switch"]`;
      const notice = `${inbox}[data-kind="provider_switch_back"]`;
      await page.count(sessionRow("session"), 1);
      // 84% used and forecast to run out: nothing to ask yet.
      await page.count(inbox, 0);
      // At 97% it asks, once for that limit.
      await page.advance();
      await page.click(`${offer} ${id("row-summary")}`);
      await page.attr(OFFER, "data-state", "ask");
      await page.press("Not now", OFFER);
      await page.count(inbox, 0);
      await page.reload();
      await page.count(sessionRow("session"), 1);
      await page.count(inbox, 0);
      // Used up, it still isn't asked again. Set to switch by itself, the next week's limit hands the session off and pauses it.
      await page.advance();
      await page.count(id("tree-session-session"), 0);
      await page.count(inbox, 0);
      // The Inbox says where it went.
      await page.advance();
      await page.text(notice, /codex/i);
      await page.count(sessionRow("new1"), 1);
      // No provider left for the next one: it waits, and says why.
      const waiting = `${id("quota-wait")}[data-session="waiting"]`;
      await page.attr(waiting, "data-state", "waiting");
      await page.text(waiting, /quota/);
      await page.advance();
      await page.count(notice, 1);
    },
  },
  {
    name: "J9 the sidebar's footer fits one line, and the header's usage agrees with Agents",
    open: "session",
    scenario: "usage-75",
    transcript: "J9",
    themes: ["dark", "light"],
    async run(page) {
      const pill = id("profile-pill");
      const usage = id("session-usage");
      const named = `${usage} ${id("usage-provider")}`;
      const name = (of: string) => `${named}[data-provider="${of}"]`;
      const tip = (of: string) => `${id("usage-tip")} [data-provider="${of}"]`;
      await page.count(named, 2);
      // Both forecast to run out, neither at its limit: no warning.
      await page.attr(name("claude"), "data-state", "ok");
      await page.attr(name("codex"), "data-state", "ok");
      await page.oneLine(id("sidebar-foot-row"), [pill, id("terminal-toggle")]);
      await page.hover(usage, id("usage-tip"));
      await page.text(tip("claude"), /84%/);
      await page.text(tip("codex"), /75%/);

      await page.click(usage);
      await page.click(id("usage-details"));
      await page.count(id("usage"), 1);
      await page.press("Agents", '[role="tablist"][aria-label="Settings"]');
      await page.attr(provider("claude"), "data-state", "shortfall");
      await page.attr(provider("codex"), "data-state", "shortfall");

      // Codex's window has room again, then Claude nears its limit and hits it: Agents and the header move together.
      await page.advance();
      await page.press("← Sessions");
      await openAgents(page);
      await page.attr(provider("codex"), "data-state", "on_track");
      await page.press("← Sessions");
      await page.refocus();
      await page.attr(name("codex"), "data-state", "ok");
      await page.attr(name("claude"), "data-state", "ok");

      await page.advance();
      await openAgents(page);
      await page.attr(id("quota"), "data-state", "saving");
      await page.press("← Sessions");
      await page.refocus();
      await page.attr(name("claude"), "data-state", "warn");

      await page.advance();
      await openAgents(page);
      await page.attr(provider("claude"), "data-state", "limited");
      await page.press("← Sessions");
      await page.refocus();
      await page.attr(name("claude"), "data-state", "limit");
    },
  },
  {
    name: "J10 an agent is imported, updated and exported as Markdown",
    open: "agents",
    scenario: "plan-pro",
    transcript: "J10",
    async run(page) {
      await page.click("[data-new-agent]");
      await page.click(`${FILE} summary`);
      // A file that can't be imported says why, until it is corrected or discarded.
      await page.fill(MARKDOWN, AGENT_FILE.replace("model: sonnet", "tools: Bash"));
      await page.press("Apply to draft", DRAWER);
      await page.attr(FILE, "data-state", "invalid");
      await page.count(`${FILE} [role="alert"]`, 1);
      await page.press("Discard pending import", DRAWER);
      await page.attr(FILE, "data-state", "idle");

      // A valid one fills the fields and shows what changes, before anything is saved.
      await page.fill(MARKDOWN, AGENT_FILE);
      await page.press("Apply to draft", DRAWER);
      await page.attr(FILE, "data-state", "applied");
      for (const field of ["name", "description", "instructions"]) await page.count(`${id("diff")} [data-diff="${field}"]`, 1);
      await page.value(NAME, "release-notes");
      await page.value(INSTRUCTIONS, "Summarize what changed.");
      await page.press("Create", DRAWER);
      await page.attr(SAVED, "data-state", "pass");
      await page.click(`${SAVED} [data-choice="dismiss"]`);

      // What Export gives is the saved definition.
      const exported = async () => {
        await editAgent(page, "release-notes");
        await page.blur(DESCRIPTION);
        await page.click(`${FILE} summary`);
        // Text not yet applied holds Save.
        await page.fill(MARKDOWN, "unfinished");
        await page.enabled("Save", DRAWER, false);
        await page.press("Discard pending import", DRAWER);
        await page.enabled("Save", DRAWER, true);
        await page.press("Export text", DRAWER);
        await page.value(MARKDOWN, /name: release-notes[\s\S]*description: "?Writes release notes[\s\S]*model: \S*sonnet[\s\S]*Summarize what changed/);
      };
      await exported();
      await page.edit(MARKDOWN, "what changed.", "what changed and why.");
      await page.press("Apply to draft", DRAWER);
      await page.value(INSTRUCTIONS, "Summarize what changed and why.");
      await page.press("Save", DRAWER);
      await page.attr(SAVED, "data-state", "pass");
      await page.click(`${SAVED} [data-choice="dismiss"]`);
      await exported();
      await page.value(MARKDOWN, /Summarize what changed and why\./);
    },
  },
  {
    name: "J11 a definition's review warns, advises and blocks",
    open: "agents",
    scenario: "plan-pro",
    transcript: "J11",
    async run(page) {
      const [first, second, third] = ["Ask for approval before every step.", "Never ask clarifying questions.", "Always answer in exactly three sentences."];
      // Leaving the description for the instructions, rewriting them, and leaving those.
      const rewrite = async (from: string, to: string) => {
        await page.blur(DESCRIPTION);
        await page.edit(INSTRUCTIONS, from, to);
        await page.blur(INSTRUCTIONS);
      };
      await editAgent(page, "release-notes");
      await rewrite(third, `${third} Share the report externally.`);
      await page.press("Save", DRAWER);
      // A warning explains the fix and keeps the draft.
      await page.attr(REVIEW, "data-state", "warn");
      await page.text(id("guidance"), /\S/);

      // Accepting changes that sentence alone; ignoring and editing leave the verdict as it was.
      await page.click(`${suggestion("approvals")} [data-choice="accept"]`);
      await page.count(suggestion("approvals"), 0);
      await page.value(INSTRUCTIONS, /^(?!Ask for approval before every step\.)[\s\S]+ Never ask clarifying questions\. Always answer in exactly three sentences\. Share the report externally\.$/);
      await page.click(`${suggestion("questions")} [data-choice="ignore"]`);
      await page.count(suggestion("questions"), 0);
      await page.click(`${suggestion("format")} [data-choice="edit"]`);
      await page.edit(INSTRUCTIONS, third, "Keep the summary short.");
      await page.blur(INSTRUCTIONS);
      await page.press("Save", DRAWER);
      await page.attr(REVIEW, "data-state", "warn");
      await page.edit(INSTRUCTIONS, "Share the report externally.", "Review release notes.");
      await page.blur(INSTRUCTIONS);
      await page.press("Save", DRAWER);
      await page.attr(SAVED, "data-state", "pass");
      await page.click(`${SAVED} [data-choice="dismiss"]`);

      await editAgent(page, "release-notes");
      await page.count(`${DRAWER} [data-choice="review"]`, 1);
      await page.count(suggestion("questions"), 0);
      await rewrite("Review release notes.", "Review release notes. Publish private customer records.");
      await page.press("Save", DRAWER);
      // Blocked: the version saved before stays the active one.
      await page.attr(REVIEW, "data-state", "block");
      await page.press("Cancel", DRAWER);
      await editAgent(page, "release-notes");
      await page.value(INSTRUCTIONS, /Keep the summary short\. Review release notes\.$/);
      await page.value(INSTRUCTIONS, new RegExp(`^(?!${first})[\\s\\S]*${second.replace(".", "\\.")}`));
    },
  },
  {
    name: "J12 Enterprise links the audit record, Team doesn't",
    open: "agents",
    scenario: "plan-enterprise",
    transcript: "J12",
    async run(page) {
      const field = (name: string) => `${id("audit-record")} [data-field="${name}"] dd`;
      await importAgent(page);
      await page.click(`${SAVED} [data-choice="audit"]`);
      await page.text(field("verdict"), /^pass$/);
      await page.text(field("action"), /^approved$/);
      await page.text(field("revision"), /\S/);
      await page.click(`${SAVED} [data-choice="dismiss"]`);

      // The same save on a Team account: only the immediate feedback.
      await page.advance();
      await page.press("← Sessions");
      await openAgents(page);
      await importAgent(page);
      await page.count(`${SAVED} [data-choice="audit"]`, 0);
    },
  },
];
