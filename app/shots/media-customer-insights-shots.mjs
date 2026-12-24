#!/usr/bin/env node
/* Renders Media's Insights page (shots/media-customer-insights.tsx), dev only:
     node shots/media-customer-insights-shots.mjs [--out dir] [--channel chrome] [--width 1440]
   cards-light.png and cards-dark.png, the whole page at 2x, to compare with the chosen mockups. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const flag = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(flag("--out", resolve(here, "out", "media-customer-insights")));
const width = Number(flag("--width", "1440"));
mkdirSync(out, { recursive: true });

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4201, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(args.includes("--channel") ? { channel: flag("--channel") } : {});
try {
  for (const theme of ["light", "dark"]) {
    const ctx = await browser.newContext({ viewport: { width, height: 1318 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    await page.goto(`${base}/shots/media-customer-insights.html?theme=${theme}`);
    await page.waitForSelector("html[data-ready]");
    const name = resolve(out, `cards-${theme}.png`);
    await page.screenshot({ path: name });
    console.log(name);
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
