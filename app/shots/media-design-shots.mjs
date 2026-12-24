#!/usr/bin/env node
/* The eight Media screens the design language is judged on, light and dark at 2x, from the built click-through, dev only:
     node shots/media-demo-build.mjs --out /path/demo.html
     node shots/media-design-shots.mjs /path/demo.html --tag before|after --out DIR
   Today, the review composer (Today's first post), Calendar feed and month, Insights, Set up, Drafts and Replies.
   PNGs: {screen}-{tag}-{light,dark}.png at 1440x1000. In light it also checks the editor's focus ring
   (focusCheck below) and exits 1 if it is wrong; --only none runs the checks without taking shots. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { chromium } from "@playwright/test";

const args = process.argv.slice(2);
const opt = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const file = resolve(args[0]);
const out = resolve(opt("--out", "out/media-design"));
const tag = opt("--tag", "after");
const only = opt("--only", "");
// --width checks a breakpoint (e.g. 1280, where Set up turns two-column); files then end -{width}.
const width = Number(opt("--width", "1440"));
const suffix = width === 1440 ? "" : `-${width}`;
mkdirSync(out, { recursive: true });

const browser = await chromium.launch();
const problems = [];

/* The field being typed in must be the one that shows a ring: the post's own
   text rings the card, a thread's next post rings only its own block. Tabs
   from the main text into post 2 of a thread and reads the outlines. */
async function focusCheck(page, open) {
  await open();
  // a new post: its words are shared by every network, so a thread can be started from the three dots
  await page.getByRole("complementary", { name: "Media sidebar" }).getByRole("button", { name: /^Calendar/ }).click();
  await page.getByRole("button", { name: /Write a post/ }).click();
  await page.locator("[data-card] .m-editor-main > textarea").fill("Cupping night is this Friday.");
  await page.getByRole("button", { name: "More", exact: true }).click();
  await page.getByRole("menuitem", { name: /Add another post to a thread/ }).click();
  await page.getByRole("textbox", { name: /^Post 2 of the thread/ }).waitFor();
  const main = page.locator("[data-card] .m-editor-main > textarea");
  const ringed = () => page.evaluate(() => {
    const card = document.querySelector("[data-card]");
    const active = document.activeElement;
    const block = active?.closest("[data-editable]");
    const on = (el) => !!el && getComputedStyle(el).outlineStyle !== "none" && parseFloat(getComputedStyle(el).outlineWidth) > 0;
    return { card: on(card), block: on(block), label: active?.getAttribute("aria-label") ?? "" };
  });
  await main.focus();
  const first = await ringed();
  if (!first.card) problems.push("focus: the card has no ring while its own text is focused");
  let state = first;
  for (let i = 0; i < 8 && !/^Post 2 of the thread/.test(state.label); i++) {
    await page.keyboard.press("Tab");
    state = await ringed();
  }
  if (!/^Post 2 of the thread/.test(state.label)) {
    const fields = await page.evaluate(() => [...document.querySelectorAll("textarea")].map((t) => t.getAttribute("aria-label")).join(", "));
    await page.screenshot({ path: resolve(out, "focus-check-failed.png") });
    problems.push(`focus: Tab never reached the thread's next post (stopped on "${state.label}"; fields: ${fields})`);
  }
  else {
    if (state.card) problems.push("focus: the card is still ringed while the thread's next post is focused");
    if (!state.block) problems.push("focus: the thread's next post has no ring of its own");
  }
}
try {
  for (const theme of ["light", "dark"]) {
    const ctx = await browser.newContext({ viewport: { width, height: 1000 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.setDefaultTimeout(5000);
    page.on("pageerror", (e) => problems.push(`pageerror: ${e.message}`));
    page.on("console", (m) => { if (m.type() === "error") problems.push(`console: ${m.text()}`); });
    const shot = async (screen) => {
      if (only && !only.split(",").includes(screen)) return;
      await page.evaluate(() => document.fonts.ready);
      await page.evaluate(() => Promise.all([...document.images].map((i) => (i.complete ? null : new Promise((r) => { i.onload = i.onerror = r; })))));
      await page.mouse.move(0, 0);
      await page.screenshot({ path: resolve(out, `${screen}-${tag}-${theme}${suffix}.png`), animations: "disabled" });
      console.log(`${screen}-${tag}-${theme}${suffix}.png`);
    };
    const open = async () => {
      await page.goto(`${pathToFileURL(file).href}?theme=${theme}`);
      await page.waitForSelector("html[data-ready]");
    };
    const sidebar = (name) => page.getByRole("complementary", { name: "Media sidebar" }).getByRole("button", { name: new RegExp(`^${name}`) }).click();

    await open();
    await shot("today");
    await page.locator("main").getByRole("button", { name: /Winter Blend/ }).first().click();
    await page.getByRole("button", { name: /^Approve/ }).first().waitFor();
    await shot("review-composer");
    if (theme === "light") await focusCheck(page, open);
    await open();
    await sidebar("Calendar");
    await page.getByRole("button", { name: "Feed", exact: true }).click();
    await shot("calendar-feed");
    await page.getByRole("button", { name: "Month", exact: true }).click();
    await shot("calendar-month");
    await sidebar("Insights");
    await shot("insights");
    await sidebar("Drafts");
    await shot("drafts");
    await sidebar("Replies");
    await shot("replies");
    await sidebar("Insights");
    await page.getByRole("button", { name: "Start over" }).click();
    await page.getByRole("heading", { name: "Set up" }).waitFor();
    await shot("setup");
    await ctx.close();
  }
} finally {
  await browser.close();
}
if (problems.length) {
  console.log(problems.join("\n"));
  process.exitCode = 1;
}
