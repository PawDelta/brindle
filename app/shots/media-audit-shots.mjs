#!/usr/bin/env node
/* Every Media page and state, light and dark, at 2x, for checking against the approved composer (dev only):
     node shots/media-audit-shots.mjs [--out DIR] [--only today,composer-review] [--theme dark,light]
   Pages come from the whole app over the fake engine (media-audit.tsx), the post editor's states from its own
   harness (media-composer.tsx). PNGs: <page>.png (dark) and <page>-light.png. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(opt("--out", resolve(here, "out", "media-audit")));
const themes = opt("--theme", "dark,light").split(",");
const only = opt("--only", "").split(",").filter(Boolean);
mkdirSync(out, { recursive: true });

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4207, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch();
const problems = [];

const sidebar = (p, name) => p.getByRole("complementary", { name: "Media sidebar" }).getByRole("button", { name: new RegExp(`^${name}`) }).click();
const click = (name) => async (p) => p.getByRole("button", { name }).first().click();
const tabTo = (name) => async (p) => p.getByRole("tab", { name }).first().click();

/* The morning review, moved on by Skip (and Approve all on the replies) until the step is the one wanted. */
const reviewTo = (want) => async (p) => {
  await p.locator("main").getByRole("button", { name: /^Review/ }).click();
  const here = async () => {
    await p.waitForSelector("[data-review]");
    if (await p.locator("[data-all-clear]").count()) return "done";
    if (await p.getByRole("radiogroup", { name: "Instead" }).count()) return "held";
    if (await p.getByRole("region", { name: /^(Draft replies|Sent for you|You send)$/ }).count()) return "replies";
    if (await p.locator("[data-card] .m-editor-main").count()) return "story";
    throw new Error("The review step could not be identified");
  };
  for (let i = 0; i < 12; i++) {
    const step = await here();
    if (step === want) return;
    if (step === "replies") {
      const all = p.getByRole("button", { name: /^Approve all/ });
      if (await all.count()) await all.click();
      await p.getByRole("button", { name: /^Continue/ }).click();
    } else await p.getByRole("button", { name: "Skip", exact: true }).first().click();
    await p.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
  }
  throw new Error(`review never reached ${want}`);
};

const checkReviewFooter = async (p, skipLabel) => {
  await p.evaluate(() => document.fonts.ready);
  const schedule = p.locator("[data-when]");
  const footer = schedule.locator("..");
  const items = [schedule, footer.getByRole("button", { name: skipLabel, exact: true }),
    footer.getByText("4 versions", { exact: true }), footer.getByRole("button", { name: "Approve", exact: true })];
  const boxes = await Promise.all(items.map((item) => item.boundingBox()));
  if (boxes.some((box) => !box)) throw new Error("Review footer is missing a schedule or action");
  const middle = boxes[0].y + boxes[0].height / 2;
  if (boxes.some((box, i) => Math.abs(box.y + box.height / 2 - middle) > 1
    || (i > 0 && box.x < boxes[i - 1].x + boxes[i - 1].width))) {
    throw new Error(`Review schedule and actions must share one row at ${p.viewportSize().width}px`);
  }
};

const reviewStoryEmail = async (p) => {
  await reviewTo("story")(p);
  await p.getByRole("tab", { name: "Email newsletter" }).click();
  const preview = p.getByRole("region", { name: "Email version" });
  const inbox = preview.getByRole("region", { name: "Inbox preview" });
  const message = preview.getByRole("article", { name: "Opened message" });
  await message.getByText("to Regulars (1,204)", { exact: true }).waitFor();
  const fields = [
    message.getByRole("textbox", { name: "Subject", exact: true }),
    inbox.getByRole("textbox", { name: "Preview text", exact: true }),
    message.getByRole("textbox", { name: /^Paragraph/ }).first(),
  ];
  if (!(await Promise.all(fields.map((field) => field.isEditable()))).every(Boolean)) {
    throw new Error("The email preview must keep its subject, preview text and body editable");
  }
  const cues = await Promise.all(fields.map((field) => field.evaluate((input) => {
    const edit = input.closest("[data-can-edit]");
    const pencil = edit?.querySelector(".m-email-pencil");
    const underline = input.matches("textarea") ? input.parentElement : input;
    return !!pencil && getComputedStyle(pencil).opacity === "1" && getComputedStyle(underline).borderBottomStyle === "dashed";
  })));
  if (!cues.every(Boolean)) throw new Error("The approved email shows its pencils and dashed underlines at rest");
  if (await preview.locator('input[type="datetime-local"], input[type="date"], input[type="time"]').count()) {
    throw new Error("Email scheduling belongs in the footer’s Change panel");
  }
  await checkReviewFooter(p, "Skip email");
};

/* name, query, what to do once it is up, viewport height */
const PAGES = [
  ["today", "view=today", async (p) => p.getByText("Slow mornings at home").waitFor(), 2000],
  ["today-empty", "view=today&data=empty"],
  ["today-loading", "view=today&data=loading"],
  ["today-error", "view=today&data=error"],
  ["review-story", "view=today", async (p) => {
    await reviewTo("story")(p);
    await p.getByRole("tab", { name: "Email newsletter" }).waitFor();
    await checkReviewFooter(p, "Skip");
  }],
  ["review-story-email", "view=today", reviewStoryEmail, 1100],
  ["review-replies", "view=today", reviewTo("replies")],
  ["review-held", "view=today", reviewTo("held")],
  ["review-done", "view=today", reviewTo("done")],
  ["calendar-feed", "view=calendar", click("Feed")],
  ["calendar-month", "view=calendar", click("Month")],
  ["calendar-empty", "view=calendar&data=empty"],
  ["calendar-loading", "view=calendar&data=loading"],
  ["calendar-error", "view=calendar&data=error"],
  ["write-a-post", "view=calendar", click(/Write a post/)],
  ["drafts", "view=drafts"],
  ["drafts-empty", "view=drafts&data=empty"],
  ["drafts-loading", "view=drafts&data=loading"],
  ["drafts-error", "view=drafts&data=error"],
  ["replies", "view=replies"],
  ["replies-listening", "view=replies", tabTo(/^Listening/)],
  ["replies-outreach", "view=replies", tabTo(/^Outreach/)],
  ["replies-empty", "view=replies&data=empty"],
  ["replies-loading", "view=replies&data=loading"],
  ["replies-error", "view=replies&data=error"],
  ["automation", "screen=settings", async (p) => p.getByRole("tab", { name: "Automation" }).or(p.getByRole("button", { name: "Automation", exact: true })).first().click()],
  ["automation-offer", "screen=inbox", click(/Send Bluesky thank-yous/), 1800],
  ["launches", "view=launches&item=winter-blend", async (p) => {
    await p.locator('[data-hold="page"]').waitFor();
  }],
  ["launches-made", "view=launches", async (p) => {
    await p.locator('[data-launch="winter-blend"]').waitFor();
    await p.getByRole("region", { name: "Ended" }).locator('[data-launch="gift-boxes"]').waitFor();
  }],
  ["launches-new", "view=launches", async (p) => {
    await p.getByRole("button", { name: "New launch" }).click();
    const sheet = p.getByRole("dialog", { name: "New launch" });
    await sheet.getByLabel("Name", { exact: true }).fill("Spring Blend");
    await sheet.getByLabel("Launch day").fill("2027-03-04T09:00");
    await sheet.getByLabel("What it's about").fill("A bright spring coffee with notes of apricot and honey.");
    await sheet.getByRole("button", { name: "Until a page is live" }).click();
    await sheet.getByLabel("Page that has to be live").fill("https://fernhill.coffee/spring-blend");
  }],
  ["launches-tell", "view=launches", async (p) => {
    await p.getByRole("textbox", { name: "Tell Encore" }).fill(
      "Our February Blend launches February 6 at 9am. Hold the posts until fernhill.coffee/february-blend is live.",
    );
    await p.getByRole("button", { name: "Tell Encore" }).click();
    await p.getByRole("region", { name: "What Encore understood" }).waitFor();
  }],
  ["launches-offer", "view=today&launchOffer=1", async (p) => {
    await p.getByRole("list", { name: "Launch offers" }).getByRole("button", { name: "Set up" }).waitFor();
  }],
  ["launches-empty", "view=launches&data=empty"],
  ["launches-loading", "view=launches&data=loading"],
  ["launches-error", "view=launches&data=error"],
  ["insights", "view=insights", undefined, 1400],
  ["insights-empty", "view=insights&data=empty"],
  ["insights-loading", "view=insights&data=loading"],
  ["insights-error", "view=insights&data=error"],
  ["sent", "view=sent", undefined, 1300],
  ["sent-week", "view=sent", click("Your week"), 1300],
  ["sent-empty", "view=sent&data=empty"],
  ["sent-loading", "view=sent&data=loading"],
  ["sent-error", "view=sent&data=error"],
  ["sources", "view=sources"],
  ["sources-empty", "view=sources&data=empty"],
  ["sources-loading", "view=sources&data=loading"],
  ["sources-error", "view=sources&data=error"],
  ["accounts", "view=accounts&item=a6"],
  ["accounts-email", "view=accounts", click(/^Mailchimp/)],
  ["accounts-email-add", "view=accounts", click(/Add an email tool|Add email tool|Connect an email/)],
  ["accounts-empty", "view=accounts&data=empty"],
  ["accounts-loading", "view=accounts&data=loading"],
  ["accounts-error", "view=accounts&data=error"],
  ["pause", "view=pause&item=a6"],
  ["setup", "view=setup", undefined, 1300],
  ["setup-loading", "view=setup&data=loading"],
  ["setup-error", "view=setup&data=error"],
  ["team", "view=team", undefined, 1200],
  ["team-loading", "view=team&data=loading"],
  ["team-error", "view=team&data=error"],
  ["settings", "screen=settings", async (p) => p.getByText("Share anonymous results").scrollIntoViewIfNeeded().catch(async () => p.getByText(/^Encore$/).first().scrollIntoViewIfNeeded())],
  ["profile-photo", "view=today", async (p) => p.getByTestId("media-profile").click()],
  ["emoji", "view=calendar", async (p) => {
    await p.getByRole("button", { name: /Write a post/ }).click();
    await p.getByRole("button", { name: /emoji/i }).first().click();
  }],
  ["not-found-search", "view=today", async (p) => p.getByRole("searchbox", { name: "Search Encore" }).fill("zzzz")],
];

const tab = async (p, name) => {
  const it = p.getByRole("tab", { name });
  if (await it.count()) return it.click();
  await p.getByRole("button", { name: "Add network" }).click();
  await p.getByRole("menuitem", { name }).click();
};
const shape = async (p, name) => {
  await p.getByRole("tab", { selected: true }).click();
  await p.getByRole("menuitemradio", { name }).click();
  await p.keyboard.press("Escape");
};
/* The post editor's states and preview shapes, over media-composer.tsx: name, scene, steps. */
const COMPOSER = [
  ["composer-review", "some", async (p) => {
    await tab(p, /^Email newsletter$/);
    await p.getByRole("tab", { name: "Email newsletter" }).waitFor();
    await tab(p, /^LinkedIn/);
  }],
  ["composer-x", "review", (p) => tab(p, /^X/)],
  ["composer-bluesky", "review", (p) => tab(p, /^Bluesky/)],
  ["composer-tweak", "tweak", async (p) => { await tab(p, /^X/); await p.getByRole("textbox", { name: "Post text for X" }).click(); }],
  ["composer-ask", "review", async (p) => {
    await tab(p, /^Bluesky/);
    const ask = p.getByRole("textbox", { name: "Ask Encore to change it" });
    await ask.fill("Make it friendlier and mention the open day");
    await ask.press("Enter");
    await p.getByRole("button", { name: "Keep" }).waitFor();
  }],
  ["composer-new", "new", (p) => p.getByRole("textbox", { name: /Post text for/ }).click()],
  ["composer-change", "review", async (p) => { await tab(p, /^LinkedIn/); await p.getByRole("button", { name: "Change" }).click(); }],
  ["composer-menu", "review", async (p) => { await tab(p, /^LinkedIn/); await p.getByRole("button", { name: "More" }).click(); }],
  ["composer-instagram", "review", (p) => tab(p, /^Instagram/)],
  /* A link card is only drawn for a post with no picture. */
  ["composer-x-link-card", "linkonly", async (p) => { await tab(p, /^Instagram/); await tab(p, /^X/); await shape(p, "Link card"); }],
  ["composer-facebook", "review", async (p) => { await tab(p, /^Facebook/); await shape(p, "Link share"); }],
  ["composer-needs-video", "review", (p) => tab(p, /^YouTube/)],
  ["composer-phone", "review", async (p) => { await tab(p, /^LinkedIn/); await shape(p, "Phone"); }],
  ["composer-youtube-short", "video", (p) => tab(p, /^YouTube/)],
  ["composer-reel", "video", async (p) => { await tab(p, /^Instagram/); await shape(p, "Reel"); }],
  ["composer-tiktok", "video", (p) => tab(p, /^TikTok/)],
  ["composer-add-network", "some", async (p) => {
    await p.getByRole("button", { name: "Add network" }).click();
    await p.getByRole("menuitem", { name: "Email newsletter" }).waitFor();
  }],
];

try {
  for (const theme of themes) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 1000 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.setDefaultTimeout(8000);
    let current = "";
    page.on("pageerror", (e) => problems.push(`${current} ${theme} pageerror: ${e.message}`));
    const jobs = [
      ...PAGES.map(([name, query, act, height]) => ({ name, url: `/shots/media-audit.html?theme=${theme}&${query}`, act, height })),
      ...COMPOSER.map(([name, scene, act]) => ({ name, url: `/shots/media-composer.html?theme=${theme}&scene=${scene}`, act, height: 1080 })),
    ];
    for (const job of jobs) {
      if (only.length && !only.includes(job.name)) continue;
      current = job.name;
      const before = problems.length;
      try {
        await page.setViewportSize({ width: 1440, height: job.height ?? 1000 });
        await page.goto(`${base}${job.url}`);
        await page.waitForSelector("html[data-ready]");
        await page.waitForSelector('[aria-label="Media sidebar"], [data-testid="media-profile"], main');
        if (job.act) await job.act(page);
        await page.evaluate(() => document.fonts.ready);
        await page.evaluate(() => Promise.all([...document.images].map((i) => (i.complete ? null : new Promise((r) => { i.onload = i.onerror = r; })))));
        await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
        if (!["not-found-search"].includes(job.name)) await page.mouse.move(0, 0);
      } catch (e) {
        // a half-reached state is never saved over a render
        problems.push(`${job.name} ${theme}: ${e.message.split("\n")[0]}`);
        continue;
      }
      if (problems.length > before) continue; // the page threw while it was drawn
      const file = `${job.name}${theme === "light" ? "-light" : ""}.png`;
      await page.screenshot({ path: resolve(out, file), animations: "disabled" });
      console.log(file);
    }
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
if (problems.length) {
  console.error(problems.join("\n"));
  process.exitCode = 1;
}
