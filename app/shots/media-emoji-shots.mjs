#!/usr/bin/env node
/* Media's emoji picker over Write a post (shots/media-calendar.tsx), dev only:
     node shots/media-emoji-shots.mjs [--out shots/out/media-emoji] [--channel chrome] [--theme dark,light]
   One PNG per theme and state at 1440x900, for setting beside the approved mockups. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(opt("--out", resolve(here, "out", "media-emoji")));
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
    await page.getByRole("button", { name: /2.14.1: the fixes/ }).click();
    await page.getByRole("button", { name: "Add an emoji to your notes" }).click();
    await page.getByRole("tab", { name: "Smileys & emotion" }).waitFor();
    await page.getByRole("button", { name: "grinning face", exact: true }).waitFor();
    await shot("picker");
    await page.getByLabel("Search emoji").fill("heart");
    await page.getByRole("button", { name: "red heart", exact: true }).waitFor();
    await shot("picker-search");
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
