#!/usr/bin/env node
/* Media's post editor over a made-up coffee roaster (shots/media-composer.tsx), dev only:
     node shots/media-composer-shots.mjs [--out shots/out/media-composer] [--channel chrome] [--theme dark,light] [--only networks]
   One PNG per scene at 1440x900 (review, tweak, ask, new, change, menu), for setting beside the approved renders, and
   composer-networks-*.png for the network tabs and the preview shapes. */

import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(opt("--out", resolve(here, "out", "media-composer")));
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
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 1080 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    const suffix = theme === "light" ? "-light" : "";
    const open = async (scene) => {
      await page.goto(`${base}/shots/media-composer.html?theme=${theme}&scene=${scene}`);
      await page.waitForSelector("html[data-ready]");
    };
    const shot = async (name, set = "a2") => {
      await page.evaluate(() => document.fonts.ready);
      await page.screenshot({ path: resolve(out, `composer-${set}-${name}${suffix}.png`), animations: "disabled" });
      console.log(`composer-${set}-${name}${suffix}.png`);
    };
    // shows a network's tab, adding the network first where the post does not go there
    const tab = async (name) => {
      const it = page.getByRole("tab", { name });
      if (await it.count()) return it.click();
      await page.getByRole("button", { name: "Add network" }).click();
      await page.getByRole("menuitem", { name }).click();
    };
    // the preview's shape is in the menu of the network on screen
    const shape = async (name) => {
      await page.getByRole("tab", { selected: true }).click();
      await page.getByRole("menuitemradio", { name }).click();
      await page.keyboard.press("Escape");
    };
    await open("review");
    await tab(/^Instagram/);
    await shot("tabs", "networks");
    await tab(/^X/);
    await shape("Link card");
    await shot("x-link-card", "networks");
    await tab(/^Facebook/);
    await shape("Link share");
    await shot("needs-link-only", "networks");
    await tab(/^YouTube/);
    await shot("needs-video", "networks");
    await tab(/^LinkedIn/);
    await shape("Phone");
    await shot("phone", "networks");
    await open("video");
    await tab(/^YouTube/);
    await shot("youtube-short", "networks");
    await tab(/^Instagram/);
    await shape("Reel");
    await shot("instagram-reel", "networks");
    await tab(/^TikTok/);
    await shot("tiktok", "networks");
    await open("some");
    await page.getByRole("button", { name: "Add network" }).click();
    await shot("add-network", "networks");
    await page.setViewportSize({ width: 860, height: 1080 });
    await open("review");
    await tab(/^Instagram/);
    await shot("narrow", "networks");
    await open("one");
    await page.getByRole("button", { name: "Add network" }).click();
    await shot("add-network-narrow", "networks");
    await page.setViewportSize({ width: 1440, height: 1080 });
    if (opt("--only") === "networks") { await ctx.close(); continue; }
    await open("review");
    await page.getByRole("tab", { name: /^LinkedIn/ }).click();
    await shot("review");
    await open("tweak");
    await page.getByRole("tab", { name: /^X/ }).click();
    await page.getByRole("textbox", { name: "Post text for X" }).click();
    await shot("tweak");
    await open("review");
    await page.getByRole("tab", { name: /^Bluesky/ }).click();
    const ask = page.getByRole("textbox", { name: "Ask Encore to change it" });
    await ask.fill("Make it friendlier and mention the open day");
    await ask.press("Enter");
    await page.getByRole("button", { name: "Keep" }).waitFor();
    await shot("ask");
    await open("new");
    await page.getByRole("textbox", { name: /Post text for/ }).click();
    await shot("new");
    await open("review");
    await page.getByRole("tab", { name: /^LinkedIn/ }).click();
    await page.getByRole("button", { name: "Change" }).click();
    await shot("change");
    await open("review");
    await page.getByRole("tab", { name: /^LinkedIn/ }).click();
    await page.getByRole("button", { name: "More" }).click();
    await shot("menu");
    await ctx.close();
  }
} finally {
  await browser.close();
  await server.close();
}
