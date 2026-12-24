#!/usr/bin/env node
/* The five Media screens a palette change is judged on, light and dark, dev only:
     node shots/media-palette-shots.mjs --tag before|after [--out shots/out/media-palette]
   Today, Calendar month, Insights and Set up come from the click-through demo; the review
   composer from shots/media-composer.tsx. PNGs: {screen}-{tag}-{light,dark}.png at 1440x1080. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(opt("--out", resolve(here, "out", "media-palette")));
const tag = opt("--tag", "after");
mkdirSync(out, { recursive: true });

const server = await createServer({ root: resolve(here, ".."), configFile: resolve(here, "..", "vite.config.ts"), logLevel: "warn", server: { port: 4199, strictPort: false, host: "127.0.0.1", open: false } });
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch();
try {
  for (const theme of ["light", "dark"]) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 1080 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    const shot = async (screen) => {
      await page.evaluate(() => document.fonts.ready);
      await page.mouse.move(0, 0);
      await page.screenshot({ path: resolve(out, `${screen}-${tag}-${theme}.png`), animations: "disabled" });
      console.log(`${screen}-${tag}-${theme}.png`);
    };
    const open = async (path) => {
      await page.goto(`${base}/shots/${path}`);
      await page.waitForSelector("html[data-ready]");
    };
    const sidebar = (name) => page.getByRole("complementary", { name: "Media sidebar" }).getByRole("button", { name: new RegExp(`^${name}`) }).click();

    await open(`media-demo.html?theme=${theme}`);
    await shot("today");
    await sidebar("Calendar");
    await page.getByRole("button", { name: "Month", exact: true }).click();
    await shot("calendar-month");
    await sidebar("Insights");
    await shot("insights");
    await page.getByRole("button", { name: "Start over" }).click();
    await page.getByRole("heading", { name: "Set up" }).waitFor();
    await shot("setup");

    await open(`media-composer.html?theme=${theme}&scene=review`);
    await page.getByRole("tab", { name: /^LinkedIn/ }).click();
    await shot("review-composer");
    // Scrolled to its end, the whole Ask box has a footer's height of room between it and the footer.
    const ask = await page.getByPlaceholder("Ask Encore to change it").evaluate((input) => {
      const form = input.closest("form");
      let box = form;
      while (box && getComputedStyle(box).overflowY !== "auto") box = box.parentElement;
      box.scrollTop = box.scrollHeight;
      const at = form.getBoundingClientRect();
      const footer = box.nextElementSibling.getBoundingClientRect();
      return { top: at.top, scrollTopEdge: box.getBoundingClientRect().top, clearance: footer.top - at.bottom, footerHeight: footer.height };
    });
    console.log("ask", JSON.stringify(ask));
    if (ask.top < ask.scrollTopEdge || ask.clearance < ask.footerHeight - 1) throw new Error("the Ask box does not scroll clear of the footer");
    await shot("review-composer-end");
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
