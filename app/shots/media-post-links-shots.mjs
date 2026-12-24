#!/usr/bin/env node
/* The "View on X" links to live posts, over the fixtures, dev only:
     node shots/media-post-links-shots.mjs --out <folder> [--theme light,dark]
   Today, the Calendar feed and month, a sent post opened from it, and Insights, each at 1440x900. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(opt("--out", resolve(here, "out", "media-post-links")));
const themes = opt("--theme", "light,dark").split(",");
mkdirSync(out, { recursive: true });

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4199, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(args.includes("--channel") ? { channel: opt("--channel") } : {});
try {
  for (const theme of themes) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    const open = async (path) => {
      await page.goto(`${base}/shots/${path}`);
      await page.waitForSelector("html[data-ready]");
    };
    const shot = async (name) => {
      await page.evaluate(() => document.fonts.ready);
      await page.screenshot({ path: resolve(out, `${name}-${theme}.png`) });
      console.log(`${name}-${theme}.png`);
    };
    await open(`media-insights.html?theme=${theme}`);    // Today, despite its name
    await shot("today");
    await open(`media-customer-insights.html?theme=${theme}`);
    // the page is taller than the window, and scrolls inside itself
    await page.setViewportSize({ width: 1440, height: 1318 });
    await shot("insights");
    await page.setViewportSize({ width: 1440, height: 900 });
    await open(`media-calendar.html?theme=${theme}&view=calendar`);
    await shot("calendar-feed");
    await page.getByRole("button", { name: "Month", exact: true }).click();
    await shot("calendar-month");
    await page.getByRole("button", { name: "Feed", exact: true }).click();
    await page.getByRole("button", { name: /Winter Blend arrives today/ }).click();
    await page.locator("[data-composer]").waitFor();
    await shot("calendar-sent-post");
    await open(`media-calendar.html?theme=${theme}&view=calendar&many`);
    await page.getByRole("link", { name: "View on TikTok" }).hover();
    await shot("calendar-feed-seven");
    await page.getByRole("button", { name: /Winter Blend, everywhere/ }).click();
    await page.getByRole("button", { name: /View post/ }).click();
    await shot("sent-post-seven-menu");
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
