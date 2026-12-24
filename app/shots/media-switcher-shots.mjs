#!/usr/bin/env node
/* The post editor's network switcher over its demo (shots/media-composer.tsx), dev only:
     node shots/media-switcher-shots.mjs [--out shots/out/media-switcher]
   built-{light,dark}.png show a five-network post on LinkedIn; built-menu-light.png shows its menu. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const out = resolve(args.includes("--out") ? args[args.indexOf("--out") + 1] : resolve(here, "out", "media-switcher"));
mkdirSync(out, { recursive: true });

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4203, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch();
try {
  for (const theme of ["light", "dark"]) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 1080 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    const shot = async (name) => {
      await page.evaluate(() => document.fonts.ready);
      await page.screenshot({ path: resolve(out, name), animations: "disabled" });
      console.log(name);
    };
    await page.goto(`${base}/shots/media-composer.html?theme=${theme}&scene=review`);
    await page.waitForSelector("html[data-ready]");
    const linkedin = page.getByRole("tab", { name: /^LinkedIn/ });
    await linkedin.click();
    await page.mouse.move(0, 0);
    await page.evaluate(() => document.activeElement?.blur());
    await shot(`built-${theme}.png`);
    if (theme === "light") {
      await linkedin.click();
      await page.mouse.move(0, 0);
      await shot(`built-menu-${theme}.png`);
    }
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
