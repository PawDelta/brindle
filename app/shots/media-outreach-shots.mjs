#!/usr/bin/env node
/* node shots/media-outreach-shots.mjs [--out shots/out/media-outreach] [--scene a,b] [--theme dark,light] [--channel chrome]
   Media's Replies (with Listening and Outreach), Automation and the Inbox's automation offer, over their fixtures
   (shots/media-outreach.tsx), as PNGs to set beside the approved mockups. Dev only. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (name, fallback) => (args.includes(`--${name}`) ? args[args.indexOf(`--${name}`) + 1] : fallback);
const out = resolve(opt("out", resolve(here, "out", "media-outreach")));
const scenes = opt("scene", "replies,listening,listening-send,listening-folded,outreach,automation,offer").split(",");
const themes = opt("theme", "dark,light").split(",");
const channel = opt("channel", "");
mkdirSync(out, { recursive: true });

const server = await createServer({ root: resolve(here, ".."), configFile: resolve(here, "..", "vite.config.ts"), logLevel: "warn", server: { port: 4199, strictPort: false, host: "127.0.0.1", open: false } });
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(channel ? { channel } : {});
try {
  for (const theme of themes) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    for (const scene of scenes) {
      await page.goto(`${base}/shots/media-outreach.html?theme=${theme}&scene=${scene}`);
      await page.waitForSelector("html[data-ready]");
      if (scene === "listening-send") {
        await page.getByRole("button", { name: /Lena Brooks/ }).click();
        await page.getByRole("button", { name: /You send/ }).last().click();
      }
      if (scene === "listening-folded") await page.getByRole("button", { name: /Set aside/ }).click();
      await page.evaluate(() => document.fonts.ready);
      await page.screenshot({ path: resolve(out, `${scene}-${theme}.png`), animations: "disabled" });
      console.log(`${scene}-${theme}.png`);
    }
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
