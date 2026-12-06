#!/usr/bin/env node
/* The drawn session view's conversation (shots/native-conversation.tsx) on its fixture logs, dev only:
     node shots/native-conversation-shots.mjs --out <dir> [--scene lead,long] [--channel chrome]
   Each scene in light and dark as <scene>-<theme>.png, to set beside the round-3 design's renders. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const option = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(option("--out", "native-conversation-out"));
mkdirSync(out, { recursive: true });

const SCENES = (option("--scene", "") || "waiting,working,error,stopped,long,lead").split(",");

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4208, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(args.includes("--channel") ? { channel: option("--channel") } : {});
try {
  for (const theme of ["light", "dark"]) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 960 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    for (const scene of SCENES) {
      await page.goto(`${base}/shots/native-conversation.html?theme=${theme}&f=${scene}`);
      await page.waitForSelector("html[data-ready]");
      await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
      const file = resolve(out, `${scene}-${theme}.png`);
      await page.locator("#frame").screenshot({ path: file });
      console.log(file);
    }
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
