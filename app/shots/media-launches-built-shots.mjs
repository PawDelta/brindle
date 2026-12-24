#!/usr/bin/env node
/* Renders the Launches the person makes (shots/media-launches-built.tsx), dev only:
     node shots/media-launches-built-shots.mjs [--out <dir>] [--channel chrome] [--theme dark,light]
   One PNG per screen and theme at 1440x900, 2x. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const flag = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(flag("--out", resolve(here, "out", "media-launches-built")));
mkdirSync(out, { recursive: true });
const themes = flag("--theme", "light,dark").split(",");

/* name, screen, and what the person does on it before the picture is taken */
const SCREENS = [
  ["01-launches", "list"],
  ["02-new-launch", "new"],
  ["03-plan", "plan"],
  ["04-send-one-early", "send-now"],
  ["05-edit-move-day", "edit", async (page) => {
    await page.fill('[role="dialog"] input[type="datetime-local"]', "2026-12-18T09:00");
    await page.waitForSelector("[data-move-preview]");
  }],
  ["06-end-launch", "end"],
  ["07-tell-media", "tell", async (page) => {
    await page.fill('input[aria-label="Tell Encore"]', "Winter Blend is out Thursday 9am. Don't say anything before the shop page is up.");
  }],
  ["08-read-back", "read-back"],
  ["09-change-read-back", "change"],
  ["10-today-offer", "offer"],
  ["11-today-offer-set-up", "offer-setup"],
];

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4198, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(args.includes("--channel") ? { channel: flag("--channel") } : {});
try {
  for (const theme of themes) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: theme, deviceScaleFactor: 2, timezoneId: "Europe/London" });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    for (const [name, screen, act] of SCREENS) {
      await page.goto(`${base}/shots/media-launches-built.html?theme=${theme}&screen=${screen}`);
      await page.waitForSelector("html[data-ready]");
      if (act) await act(page);
      const file = resolve(out, `${name}-${theme}.png`);
      await page.screenshot({ path: file });
      console.log(file);
    }
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
