#!/usr/bin/env node
/* Media's Calendar (feed, month), Write a post and Drafts over the fixtures (shots/media-calendar.tsx), dev only:
     node shots/media-calendar-shots.mjs [--out shots/out/media-calendar] [--channel chrome] [--theme dark,light]
   One PNG per view at 1440x900, for setting beside the approved mockups. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(opt("--out", resolve(here, "out", "media-calendar")));
const themes = opt("--theme", "dark,light").split(",");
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
    const shot = async (name) => {
      await page.evaluate(() => document.fonts.ready);
      await page.screenshot({ path: resolve(out, `${name}-${theme}.png`) });
      console.log(`${name}-${theme}.png`);
    };
    await page.goto(`${base}/shots/media-calendar.html?theme=${theme}&view=calendar`);
    await page.waitForSelector("html[data-ready]");
    await shot("calendar-feed");
    await page.getByRole("button", { name: "Month", exact: true }).click();
    await shot("calendar-month");
    await page.getByRole("button", { name: "Feed", exact: true }).click();
    // the post editor has its own shots (media-composer-shots.mjs)
    await page.getByRole("navigation", { name: "Media" }).getByRole("button", { name: /Drafts/ }).click();
    await shot("drafts");
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
