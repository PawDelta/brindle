#!/usr/bin/env node
/* Headless click-through of the built Media demo, dev only:
     node shots/media-demo-check.mjs [/path/clickable-full.html] [--shots dir]   (no path: the handed-over demo in ~/Documents)
   Clicks every sidebar item, opens a draft, a calendar post, Write a post and Replies, approves a story in the
   review, walks Settings, Pause and Set up, and fails on any
   console error, page error or request that is not the file itself, or when brindle.redact.mask would change a line
   of the file (media-demo-mask.mjs; needs uv). */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { chromium } from "@playwright/test";
import { maskProblems } from "./media-demo-mask.mjs";

const args = process.argv.slice(2);
const given = args[0]?.startsWith("--") ? undefined : args[0];
// with no file named, the demo that gets handed over is checked as it stands: a missing or broken one fails
const file = resolve(given ?? join(homedir(), "Documents", "brindle-media-agent", "workflows", "built", "clickable-full.html"));
console.log("checking", file);
const shots = args.includes("--shots") ? resolve(args[args.indexOf("--shots") + 1]) : null;
if (shots) mkdirSync(shots, { recursive: true });

const problems = [];
const stray = [];
const browser = await chromium.launch();
const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
page.setDefaultTimeout(5000);
page.on("console", (m) =>{ if (m.type() === "error" || m.type() === "warning") problems.push(`console ${m.type()}: ${m.text()}`); });
page.on("pageerror", (e) => problems.push(`pageerror: ${e.message}`));
page.on("request", (r) => { if (!r.url().startsWith("file:")) stray.push(r.url()); });

const log = (s) => console.log(s);
const snap = async (name) => { if (shots) await page.screenshot({ path: resolve(shots, `${name}.png`) }); };
const heading = async () => (await page.locator("main h1:visible").first().textContent({ timeout: 3000 }).catch(() => null)) ?? "(none)";
const sidebar = page.getByRole("complementary", { name: "Media sidebar" });
const must = (cond, what) => { if (!cond) problems.push(`check failed: ${what}`); };

try {
  await page.goto(pathToFileURL(file).href);
  await page.waitForSelector("html[data-ready]");
  must((await heading()) !== "(none)", "a page heading on first paint");
  log(`start: ${await heading()}`);
  must(/today/i.test(await sidebar.locator("[aria-current=page]").first().textContent()), "opens on Today");
  await snap("today");

  for (const name of ["Today", "Calendar", "Drafts", "Replies", "Launches", "Insights", "Sources", "Accounts", "Settings"]) {
    await sidebar.getByRole("button", { name: new RegExp(`^${name}`) }).click();
    await page.waitForTimeout(150);
    const h = await heading();
    const current = (await sidebar.locator("[aria-current=page]").first().textContent())?.trim() ?? "";
    log(`${name}: heading "${h}", sidebar "${current}"`);
    must(current.startsWith(name), `${name} is the current sidebar item`);
    const text = (await page.locator("main").innerText()).trim();
    if (name === "Settings") must(h.startsWith("Settings"), "Settings opens the Team page");
    must(text.length > 40, `${name} draws something`);
    await snap(name.toLowerCase());
  }

  // every way into the post editor, and Replies, opens: a call missing from the demo's client blanks the app
  const editor = page.getByRole("textbox", { name: /^Post text for/ });
  const drafts = page.getByRole("list", { name: "Saved drafts" });
  await sidebar.getByRole("button", { name: /^Drafts/ }).click();
  await drafts.getByRole("button").first().click();
  await editor.waitFor();
  must((await editor.inputValue()).length > 0, "a draft opens with its words");
  await snap("draft");
  await sidebar.getByRole("button", { name: /^Calendar/ }).click();
  await page.getByRole("button", { name: /Winter Blend is back/ }).first().click();
  await editor.waitFor();
  must((await editor.inputValue()).length > 0, "a calendar post opens with its words");
  await snap("calendar-post");
  await sidebar.getByRole("button", { name: /^Calendar/ }).click();
  await page.getByRole("button", { name: "Write a post" }).click();
  await page.getByRole("button", { name: /^Draft with Media from/ }).first().click();
  await page.getByRole("button", { name: /^Draft with Media from/ }).first().waitFor({ state: "detached" });
  must((await editor.inputValue()).length > 0, "Draft with Media puts words in a new post");
  await snap("write");
  await sidebar.getByRole("button", { name: /^Replies/ }).click();
  const waiting = page.getByRole("region", { name: "Waiting" }).getByRole("listitem");
  await waiting.first().waitFor();
  const before = await waiting.count();
  await page.getByRole("button", { name: /^Approve/ }).first().click();
  await waiting.nth(before - 1).waitFor({ state: "detached" });
  log("opened a draft, a calendar post, Write a post and Replies");

  // Drafts: words rewritten for one network stay that network's, and are there when the draft is opened again
  const tab = (name) => page.getByRole("tab", { name: new RegExp(`^${name}`) });
  // found by its words, not its title: saving names a draft after its first line, as the engine does
  const refill = drafts.getByRole("button", { name: /Bring your tin back/ }).first();
  await sidebar.getByRole("button", { name: /^Drafts/ }).click();
  await refill.click();
  await tab("Bluesky").click();
  await page.getByRole("button", { name: "Edit for Bluesky only" }).click();
  await page.getByRole("textbox", { name: "Post text for Bluesky" }).fill("Only on Bluesky: bring your tin back.");
  await page.getByRole("button", { name: "Back to Drafts" }).click();
  await refill.click();
  await tab("Bluesky").click();
  must((await page.getByRole("textbox", { name: "Post text for Bluesky" }).inputValue()) === "Only on Bluesky: bring your tin back.", "the saved draft reopens with the rewrite");
  await tab("X").click();
  must((await page.getByRole("textbox", { name: "Post text for X" }).inputValue()).includes("Only on Bluesky") === false, "a rewrite for one network leaves the others alone");
  await snap("draft-reopened");
  log("drafts: rewrote one network's words");

  // words the person wrote that are too long still offer Shorten
  await sidebar.getByRole("button", { name: /^Drafts/ }).click();
  await drafts.getByRole("button", { name: /A week of Winter Blend/ }).first().click();
  must(await page.getByRole("button", { name: "Shorten for Bluesky" }).count() === 1, "the person's own over-long words offer Shorten");

  // approve a story in the morning review: Media's drafts arrive fitted, so nothing to shorten
  await sidebar.getByRole("button", { name: /^Today/ }).click();
  await page.getByRole("button", { name: /^Review/ }).click();
  await snap("review");
  must(await page.getByRole("button", { name: /^Shorten/ }).count() === 0, "a Media draft offers no Shorten");
  await page.getByRole("button", { name: "Approve", exact: true }).click();
  await page.getByText(/^2 of \d+$/).waitFor(); // on to the second story
  log("approved a story in review");
  await snap("review-approved");

  // the held post: its suggested way out is editable words, and "Write your own" starts empty and keeps the customer's name out
  await sidebar.getByRole("button", { name: /^Today/ }).click();
  await page.getByRole("button", { name: /Gift boxes are in/ }).first().click();
  const post = page.getByRole("textbox", { name: "The post" });
  const proceed = page.getByRole("button", { name: /Continue/ });
  must((await post.inputValue()).includes("Thanks to everyone who ordered early."), "the held post opens on its suggested words");
  await snap("held");
  await page.getByRole("radio", { name: /Write your own/ }).check({ force: true });
  must((await post.inputValue()) === "", "Write your own starts empty");
  must(await proceed.isDisabled(), "an empty own post cannot continue");
  await post.fill("Thanks Harbour Hotel!");
  must((await page.getByRole("status").first().textContent())?.includes("Harbour Hotel"), "the private customer's name is flagged in own words");
  must(await proceed.isDisabled(), "an own post naming the customer cannot continue");
  await post.fill("Gift boxes are in. Thanks for ordering early.");
  must(await proceed.isEnabled(), "an own post without the name can continue");
  await snap("held-own");
  await proceed.click();
  await page.getByRole("button", { name: "Back to Today" }).click();
  const heldRow = page.getByRole("button", { name: /Gift boxes are in/ }).first();
  must((await heldRow.textContent())?.includes("Thanks for ordering early.") === true, "Today shows the post as typed");
  log("held post: wrote its own words");

  // Settings: Team, its Settings link, General, Automation
  await sidebar.getByRole("button", { name: /^Settings/ }).click();
  await page.locator("main h1:visible button", { hasText: "Settings" }).click();
  log(`settings: ${await heading()}`);
  await page.getByRole("tab", { name: "Automation" }).click();
  await page.waitForTimeout(150);
  must((await page.locator("main").innerText()).length > 80, "Automation draws something");
  await snap("automation");
  await page.getByRole("tab", { name: "General" }).click();
  must(await page.getByRole("switch", { name: "Media" }).count() === 1, "the Media switch is in General");
  await snap("settings");

  // Accounts -> a paused account's page
  await sidebar.getByRole("button", { name: /^Accounts/ }).click();
  const pauseLink = page.getByRole("button", { name: /paused|Paused|Pause/i }).first();
  if (await pauseLink.count()) { await pauseLink.click(); await page.waitForTimeout(150); log(`from Accounts: ${await heading()}`); await snap("pause"); }

  // Start over -> Set up -> Later -> Today
  await page.getByRole("button", { name: "Start over" }).click();
  await page.waitForTimeout(150);
  log(`start over: ${await heading()}`);
  must((await heading()) === "Set up", "Start over opens Set up");
  await snap("setup");
  // Set up: "Write your own" starts from the voice shown, and an empty box waits for words
  const start = page.getByRole("button", { name: /Start drafting/ });
  if (await page.getByRole("button", { name: /^Connect X/ }).count()) await page.getByRole("button", { name: /^Connect X/ }).first().click();
  await page.getByRole("radio", { name: "Write your own" }).check({ force: true });
  const first = page.getByLabel("Write the first post");
  must((await first.inputValue()).length > 0, "Write your own starts from the voice shown");
  await first.fill("  ");
  must(await start.isDisabled(), "Start drafting waits for words in Write your own");
  await first.fill("2.14 is out. Per-host metrics, finally.");
  must(await start.isEnabled(), "Start drafting is ready once the post has words");
  await snap("setup-own");
  log("set up: wrote its own first post");
  await page.getByRole("button", { name: "Later" }).click();
  await page.waitForTimeout(150);
  must((await sidebar.locator("[aria-current=page]").first().textContent())?.startsWith("Today"), "Later goes back to Today");
} catch (e) {
  // a step that cannot go on (the app gone blank) is reported beside the page error that caused it
  problems.push(`step failed: ${e.message}`);
  await snap("failed");
} finally {
  await browser.close();
}

problems.push(...maskProblems(file));
if (stray.length) problems.push(`requests beyond the file: ${stray.slice(0, 5).join(", ")}`);
if (problems.length) {
  console.error(problems.join("\n"));
  process.exit(1);
}
log("ok: no console errors, no requests beyond the file, nothing the log masker would change");
