#!/usr/bin/env node
/* The product menu in both sidebars, dev only:
     node shots/dev-switcher-shots.mjs [--out shots/out/dev-switcher] */
import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const out = resolve(args.includes("--out") ? args[args.indexOf("--out") + 1] : resolve(here, "out", "dev-switcher"));
mkdirSync(out, { recursive: true });
const server = await createServer({ root: resolve(here, ".."), configFile: resolve(here, "..", "vite.config.ts"), logLevel: "warn", server: { port: 4207, strictPort: false, host: "127.0.0.1", open: false } });
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch();
try {
  for (const theme of ["dark", "light"]) {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    await page.goto(`${base}/shots/preview.html?scene=media-accounts&theme=${theme}`);
    await page.waitForSelector("html[data-ready]");
    const shot = (name) => page.screenshot({ path: resolve(out, `${name}-${theme}.png`), animations: "disabled" });
    const media = page.getByRole("complementary", { name: "Media sidebar" });
    await media.locator("[aria-haspopup=menu]").click();
    await shot("media-open");
    await media.getByTestId("product-dev").click();
    await page.getByTestId("product-switch").waitFor();
    await page.mouse.move(700, 700);
    await shot("dev-closed");
    await page.getByTestId("product-switch").click();
    await page.mouse.move(700, 700);
    await shot("dev-open");
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
