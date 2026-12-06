#!/usr/bin/env node
/* How a visual's own page looks under the app's theme, in a browser (dev only):
     node shots/visual-theme-shots.mjs --out <dir> [--engine webkit|chromium] [page.html ...]
   The child webview exists only in the Tauri shell, so this stands in for it: each page loads with
   the shell's theme script (src-tauri/src/visual_theme.js) run before the page's own, then gets the
   host's brindle.theme message as visual_scheme.rs `post` sends it. Every page is taken under each
   app theme with the system on the same and on the opposite scheme, plus the page as a plain
   browser shows it per system scheme (the look its author saw). One sheet per page: <name>.png.
   A page with choice groups is also taken in the app's reader (<name>-in-app.png), where it shows
   instead. WebKit by default, the engine the Mac app runs. With no pages, the repo's saved visuals
   are used. */

import "../scripts/noBrowser.mjs";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { basename, dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const flags = new Map();
const pages = [];
for (let i = 0; i < args.length; i++) {
  if (args[i].startsWith("--")) flags.set(args[i], args[++i]);
  else pages.push(resolve(args[i]));
}
const out = resolve(flags.get("--out"));
const engine = flags.get("--engine") === "chromium" ? chromium : webkit;
mkdirSync(out, { recursive: true });
if (!pages.length) {
  pages.push(...["process-leaks", "now-vs-063"].map((name) => resolve(here, "../../tests/fixtures/visuals", `${name}.page.html`)),
    resolve(here, "../src/test/fixtures/v_bfc81230923b.html"));
}

const themeScript = readFileSync(resolve(here, "../src-tauri/src/visual_theme.js"), "utf8").trim();
const SIZE = { width: 760, height: 520 };
const APP_SIZE = { width: 1180, height: 820 };
const ORIGIN = "http://visual.test";

/* One page under one system scheme; `app` null is the page with no theme script at all. */
async function take(browser, html, system, app) {
  const ctx = await browser.newContext({ viewport: SIZE, colorScheme: system });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => console.log("pageerror", e.message));
  if (app) await page.addInitScript(`(${themeScript})();`);
  await page.route(`${ORIGIN}/**`, (route) => route.fulfill({ contentType: "text/html; charset=utf-8", body: html }));
  await page.goto(`${ORIGIN}/page`);
  if (app) {
    await page.evaluate((message) => {
      window.dispatchEvent(new MessageEvent("message", { data: message, origin: "brindle://host" }));
    }, { type: "brindle.theme", scheme: app, vars: {} });
  }
  // The script's own pass over later changes runs in a microtask; a frame later it has painted.
  await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  const shot = await page.screenshot();
  const state = await page.evaluate(() => {
    const root = document.documentElement;
    const body = document.body;
    return {
      theme: root.getAttribute("data-theme"), style: root.getAttribute("style"),
      canvas: getComputedStyle(root).backgroundColor, ground: getComputedStyle(body).backgroundColor, ink: getComputedStyle(body).color,
    };
  });
  await ctx.close();
  return { shot, state };
}

/* A page with its own choice groups shows in the app's own webview instead (InlineChoices): the
   reader over the fake daemon, with the page handed to shots/visuals.tsx. */
async function takeInApp(browser, base, html, system, app) {
  const ctx = await browser.newContext({ viewport: APP_SIZE, colorScheme: system });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => console.log("pageerror", e.message));
  await page.addInitScript((source) => { window.__brindleInlinePage = source; }, html);
  await page.goto(`${base}/shots/visuals.html?theme=${app}`);
  await page.waitForSelector("html[data-ready]");
  await page.click('[data-testid="visuals-button"]');
  await page.click('[data-testid="visual-row-v_inline"]');
  const frame = page.frameLocator('[data-testid="visual-reader"] iframe');
  await frame.locator("[data-choice-mark]").first().waitFor();
  // The choice groups are what this view adds: bring the first into view.
  await frame.locator("fieldset[data-choice]").first().evaluate((field) => field.scrollIntoView({ block: "center" }));
  const painted = () => page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  await painted();
  const shot = await page.screenshot();
  // Then with the first option picked, so both states of an option show.
  await frame.locator("fieldset[data-choice] button[data-option]").first().click();
  await page.mouse.move(0, 0);
  await painted();
  const picked = await page.screenshot();
  const state = await frame.locator("html").evaluate((root) => {
    const body = root.ownerDocument.body;
    const view = root.ownerDocument.defaultView;
    // The unpicked option's circle, as drawn: its border, or (before it was one) its shadow.
    const mark = view.getComputedStyle(root.querySelector('[data-choice-mark="empty"]'));
    const ring = mark.borderTopStyle === "solid" ? mark.borderTopColor : mark.boxShadow;
    return { theme: root.getAttribute("data-theme"), style: root.getAttribute("style"), ground: view.getComputedStyle(body).backgroundColor, ink: view.getComputedStyle(body).color, ring };
  });
  await ctx.close();
  return { shot, picked, state };
}

async function sheet(browser, name, size, cells) {
  // Each cell at full size too, for a close look.
  mkdirSync(resolve(out, "cells"), { recursive: true });
  for (const cell of cells) writeFileSync(resolve(out, "cells", `${name} ${cell.label.replace(/[^a-z0-9]+/gi, "-")}.png`), cell.shot);
  const rows = Math.ceil(cells.length / 2);
  const ctx = await browser.newContext({ viewport: { width: 2 * size.width + 60, height: rows * (size.height + 50) + 20 } });
  const page = await ctx.newPage();
  await page.setContent(`<body style="margin:20px;background:#777;font:14px system-ui;color:#fff;display:grid;grid-template-columns:1fr 1fr;gap:20px">${
    cells.map((cell) => `<figure style="margin:0"><figcaption style="height:24px">${cell.label}</figcaption><img src="data:image/png;base64,${cell.shot.toString("base64")}" width="${size.width}" height="${size.height}"></figure>`).join("")}</body>`);
  await page.screenshot({ path: resolve(out, `${name}.png`) });
  console.log(`${name}.png`);
  await ctx.close();
}

const browser = await engine.launch();
let server = null;
try {
  for (const file of pages) {
    const html = readFileSync(file, "utf8");
    const name = basename(file).replace(/(\.page)?\.html$/, "");
    const cells = [];
    for (const [app, system] of [[null, "light"], [null, "dark"], ["light", "light"], ["light", "dark"], ["dark", "light"], ["dark", "dark"]]) {
      const { shot, state } = await take(browser, html, system, app);
      const label = app ? `app ${app}, system ${system}` : `plain browser, system ${system}`;
      console.log(`${name}: ${label}: ${JSON.stringify(state)}`);
      cells.push({ label, shot });
    }
    await sheet(browser, name, SIZE, cells);
    if (!/<fieldset[^>]*\sdata-choice/i.test(html)) continue;
    server ??= await createServer({
      root: resolve(here, ".."), configFile: resolve(here, "..", "vite.config.ts"), logLevel: "warn",
      server: { port: 4192, strictPort: false, host: "127.0.0.1", open: false },
    }).then((made) => made.listen());
    const base = server.resolvedUrls.local[0].replace(/\/$/, "");
    const inApp = [];
    for (const [app, system] of [["light", "light"], ["light", "dark"], ["dark", "light"], ["dark", "dark"]]) {
      const { shot, picked, state } = await takeInApp(browser, base, html, system, app);
      const label = `in the app: app ${app}, system ${system}`;
      console.log(`${name}: ${label}: ${JSON.stringify(state)}`);
      inApp.push({ label, shot }, { label: `${label}, first option picked`, shot: picked });
    }
    await sheet(browser, `${name}-in-app`, APP_SIZE, inApp);
  }
} finally {
  await server?.close();
  await browser.close();
}
