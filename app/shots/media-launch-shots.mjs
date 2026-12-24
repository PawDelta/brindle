#!/usr/bin/env node
/* Renders Media's Launches and Results views (shots/media-launch.tsx), dev only:
     node shots/media-launch-shots.mjs [--out shots/out/media-launch] [--channel chrome] [--theme dark]
   One PNG per view and theme at 1440x900, 2x, for checking against the approved mockups. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const flag = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(flag("--out", resolve(here, "out", "media-launch")));
mkdirSync(out, { recursive: true });
const themes = flag("--theme", "dark,light").split(",");
const VIEWS = ["launches", "receipts", "digest"];

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4199, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(args.includes("--channel") ? { channel: flag("--channel") } : {});
try {
  for (const theme of themes) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    for (const view of VIEWS) {
      await page.goto(`${base}/shots/media-launch.html?theme=${theme}&view=${view}`);
      await page.waitForSelector("html[data-ready]");
      const name = `${view}-${theme}.png`;
      await page.screenshot({ path: resolve(out, name) });
      console.log(resolve(out, name));
    }
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
