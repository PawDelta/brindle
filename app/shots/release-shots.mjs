#!/usr/bin/env node
/* The release visual pass for the plan reader (dev only): the screens a release changed, in both themes,
   over the fake daemon and shots/visuals.tsx's flags.
     node shots/release-shots.mjs --out <dir> [--channel chrome] [--only zoom,history,...]
   Groups: zoom, history, resolved, share, org, left, bars, inbox. PNGs land in <out>/<name>-<theme>.png. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (name, fallback) => (args.includes(`--${name}`) ? args[args.indexOf(`--${name}`) + 1] : fallback);
const out = resolve(opt("out", ""));
const only = opt("only", "") ? opt("only", "").split(",") : null;
mkdirSync(out, { recursive: true });

const problems = [];

const frames = () => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));

/* A scene: its url (the flags), and what to do on the page, with `snap(name, locator?)` taking a picture. */
const groups = {
  zoom: [
    ["doc=spine", async (page, snap) => {
      await openPlan(page);
      await snap("zoom-100");
      await page.getByRole("button", { name: "Zoom in" }).click();
      await snap("zoom-125");
      // 150% is two pinch notches (⌘-wheel) of 1.2 and 1.25; the buttons step by 1.25, so they pass it.
      await page.getByRole("button", { name: "Reset zoom" }).click();
      for (const deltaY of [-18.2322, -30]) await page.evaluate((dy) => document.querySelector('[data-testid="plan-doc"]').dispatchEvent(new WheelEvent("wheel", { deltaY: dy, ctrlKey: true, bubbles: true, cancelable: true })), deltaY);
      await page.locator('[data-testid="visual-zoom-reset"]', { hasText: "150%" }).waitFor();
      await snap("zoom-150");
    }],
  ],
  history: [
    ["doc=spine&history=1", async (page, snap) => {
      await openPlan(page);
      await page.locator('[data-testid="plan-rev"]').click();
      const menu = page.locator('[data-testid="plan-history-menu"]');
      await menu.getByRole("button", { name: "Restore" }).first().waitFor();
      await snap("history-menu");
      await menu.getByRole("button", { name: "Restore" }).first().click();
      await page.getByRole("dialog", { name: /Restore rev/ }).waitFor();
      await snap("history-restore-confirm");
      await page.getByRole("button", { name: "Cancel" }).click();
      await menu.getByRole("button", { name: "View" }).nth(1).click();
      await page.locator('[aria-label="Revision comparison"]').waitFor();
      await snap("history-view-revision");
    }],
    ["doc=spine&history=1&live=1", async (page, snap) => {
      await openPlan(page);
      await page.locator('[data-testid="plan-rev"]').click();
      await page.locator('[data-testid="plan-history-menu"]').getByRole("button", { name: "Restore" }).first().waitFor();
      await snap("history-restore-disabled-live");
    }],
    ["doc=spine&history=1", async (page, snap) => {
      await openPlan(page);
      await page.locator('[data-testid="plan-rev"]').click();
      await page.getByRole("button", { name: "Open full history" }).click();
      await page.getByRole("heading", { name: "History" }).waitFor();
      await page.locator('[aria-label="Revision preview"]').getByText("Changes since").or(page.locator('[aria-label="Revision preview"]').getByText("First revision")).waitFor();
      await snap("history-page");
      await page.getByRole("button", { name: /rev 2/ }).click();
      await page.locator('[aria-label="Revision preview"]').getByText("Revision 2").waitFor();
      await page.locator('[aria-label="Revision preview"]').getByText("Changes since revision 1").waitFor();
      await page.getByRole("button", { name: "Restore" }).click();
      await page.getByRole("dialog", { name: /Restore rev/ }).waitFor();
      await snap("history-page-restore-confirm");
    }],
    ["doc=spine&history=1&live=1", async (page, snap) => {
      await openPlan(page);
      await page.locator('[data-testid="plan-rev"]').click();
      await page.getByRole("button", { name: "Open full history" }).click();
      await page.getByRole("button", { name: /rev 2/ }).click();
      await page.locator('[aria-label="Revision preview"]').getByText("Revision 2").waitFor();
      await snap("history-page-restore-disabled-live");
    }],
  ],
  resolved: [
    ["doc=spine&resolved=1", async (page, snap) => {
      await openPlan(page);
      const rows = page.getByRole("button", { name: /\d+ resolved/ });
      await rows.first().scrollIntoViewIfNeeded();
      await snap("resolved-collapsed");
      for (let i = 0; i < await rows.count(); i++) await rows.nth(i).click();
      await rows.first().scrollIntoViewIfNeeded();
      await page.getByText("Resolved by").first().waitFor();
      await snap("resolved-expanded");
      // Each note opened: its words, replies and Reopen.
      const notes = page.locator('[role="note"][aria-label="Resolved comment thread"] > button[aria-expanded="false"]');
      // Open them last to first: a note that opens grows, and the ones after it move.
      const total = await notes.count();
      for (let i = total - 1; i >= 0; i--) await notes.nth(i).click();
      await page.getByRole("button", { name: "Reopen" }).first().waitFor();
      await page.getByRole("button", { name: "Reopen" }).first().scrollIntoViewIfNeeded();
      await snap("resolved-notes-open");
    }],
  ],
  share: [
    ["doc=spine&share=1&gate=waiting", async (page, snap) => {
      await openPlan(page);
      await snap("share-button");
      await page.getByRole("button", { name: "Share", exact: true }).click();
      await page.locator('[data-testid="plan-share"]').getByText("Who has access").waitFor();
      await snap("share-sheet");
    }],
  ],
  org: [
    ["doc=spine&shared=1&wrongorg=1", async (page, snap) => {
      await page.waitForSelector('[data-testid="org-switch-prompt"]');
      await snap("org-switch-plan");
    }],
  ],
  left: [
    ["doc=spine&share=1&gate=waiting&long=1", async (page, snap) => {
      await openPlan(page);
      await page.waitForSelector('[data-testid="plan-alongside"]');
      await snap("left-column-titles");
      await snap("left-column-titles-crop", page.locator('[data-testid="plan-left"]'));
    }],
  ],
  bars: [
    ["doc=spine&share=1&gate=waiting", async (page, snap) => {
      await openPlan(page);
      await snap("bar-author-waiting", page.locator('[data-testid="plan-bar"]'));
      await snap("bar-author-waiting-page");
    }],
    // Every decision picked, one required approval still out: Build waits on approvals alone.
    ["doc=spine&share=1&gate=waiting", async (page, snap) => {
      await openPlan(page);
      for (const id of ["store", "loud", "reach"]) await page.click(`#plan-decision-${id} [data-testid="plan-option"]`);
      await page.locator('[data-testid="plan-build"][data-state="blocked"]').waitFor();
      await snap("bar-author-waiting-approvals", page.locator('[data-testid="plan-bar"]'));
      await snap("bar-author-waiting-approvals-page");
    }],
    ["doc=spine&share=1&gate=ready", async (page, snap) => {
      await openPlan(page);
      for (const id of ["store", "loud", "reach"]) await page.click(`#plan-decision-${id} [data-testid="plan-option"]`);
      await snap("bar-author-ready", page.locator('[data-testid="plan-bar"]'));
      await snap("bar-author-ready-page");
    }],
    ["doc=spine&shared=1&role=required", async (page, snap) => {
      await page.locator('[data-testid="plan-sign-off"]:enabled').waitFor();
      await snap("bar-required-approve", page.locator('[data-testid="plan-bar"]'));
      await snap("bar-required-approve-page");
      await page.locator('[data-testid="plan-sign-off"]').click();
      await page.locator('[data-testid="plan-next"][data-state="signed"]').waitFor();
      await snap("bar-required-approved", page.locator('[data-testid="plan-bar"]'));
      await snap("bar-required-approved-page");
    }],
    ["doc=spine&shared=1&role=optional", async (page, snap) => {
      await page.locator('[data-testid="plan-sign-off"]:enabled').waitFor();
      await snap("bar-optional-approve", page.locator('[data-testid="plan-bar"]'));
      await snap("bar-optional-approve-page");
      await page.locator('[data-testid="plan-sign-off"]').click();
      await page.locator('[data-testid="plan-next"][data-state="signed"]').waitFor();
      await snap("bar-optional-approved", page.locator('[data-testid="plan-bar"]'));
    }],
    ["doc=spine&shared=1&role=viewonly", async (page, snap) => {
      await page.waitForSelector('[data-testid="plan-bar"]');
      await snap("bar-viewonly", page.locator('[data-testid="plan-bar"]'));
      await snap("bar-viewonly-page");
    }],
  ],
  inbox: [
    ["doc=spine&shared=1&role=required&inbox=1", async (page, snap) => {
      const row = page.locator('[data-testid="inbox-row"][data-kind="review_requested"]');
      await row.waitFor();
      await snap("inbox-review-row");
      await row.getByRole("button", { name: /^Review/ }).first().click();
      await page.locator('[data-testid="plan-sign-off"]:enabled').waitFor();
      await snap("inbox-review-opened");
    }],
  ],
  inboxorg: [
    // The Inbox's own Switch org prompt (all clear, a team org the person isn't working in), from the scenes' page.
    ["scene", async (page, snap) => {
      await page.waitForSelector('[data-testid="org-switch-prompt"]');
      await snap("org-switch-inbox");
    }],
  ],
};

async function openPlan(page) {
  const shared = page.url().includes("shared=1");
  if (!shared) {
    await page.click('[data-testid="visuals-button"]');
    await page.click('[data-testid="visual-row-v_31aa"]');
    await page.waitForSelector('[data-testid="plan-design-doc"]');
  } else await page.waitForSelector('[data-testid="plan-design-doc"], [data-testid="plan-verdict"]');
  await page.waitForSelector('[data-testid="plan-bar"], [data-testid="plan-verdict"]');
}

const unknown = (only ?? []).filter((g) => !(g in groups));
if (unknown.length) {
  console.error(`Unknown group(s): ${unknown.join(", ")}. Groups: ${Object.keys(groups).join(", ")}`);
  process.exit(2);
}

const server = await createServer({ root: resolve(here, ".."), configFile: resolve(here, "..", "vite.config.ts"), logLevel: "warn", server: { port: 4197, strictPort: false, host: "127.0.0.1", open: false } });
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(opt("channel", "") ? { channel: opt("channel", "") } : {});

try {
  for (const theme of ["light", "dark"]) {
    for (const [group, scenes] of Object.entries(groups)) {
      if (only && !only.includes(group)) continue;
      for (const [flags, run] of scenes) {
        const context = await browser.newContext({ viewport: { width: 1440, height: 960 }, colorScheme: theme });
        const page = await context.newPage();
        page.on("pageerror", (e) => problems.push(`${group} ${flags} ${theme}: ${e.message}`));
        const snap = async (name, locator) => {
          await page.evaluate(frames);
          const file = `${name}-${theme}.png`;
          if (locator) await locator.screenshot({ path: resolve(out, file), animations: "disabled" });
          else await page.screenshot({ path: resolve(out, file), animations: "disabled" });
          console.log(file);
        };
        try {
          const url = flags === "scene" ? `${base}/shots/preview.html?scene=inbox-clear&theme=${theme}` : `${base}/shots/visuals.html?theme=${theme}&${flags}`;
          await page.goto(url);
          await page.waitForSelector("html[data-ready]");
          await run(page, snap);
        } catch (e) {
          problems.push(`${group} ${flags} ${theme}: ${String(e.message).split("\n")[0]}`);
          await page.screenshot({ path: resolve(out, `FAILED-${group}-${flags.replace(/[^a-z0-9]+/gi, "_")}-${theme}.png`) }).catch(() => {});
        }
        await context.close();
      }
    }
  }
} finally {
  await browser.close();
  await server.close();
}
if (problems.length) {
  console.log(`\nPROBLEMS\n${problems.join("\n")}`);
  process.exitCode = 1;
}
