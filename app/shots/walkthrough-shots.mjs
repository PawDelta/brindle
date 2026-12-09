#!/usr/bin/env node
/* node shots/walkthrough-shots.mjs --name after-720 [--size 720x480] [--theme light] [--out <dir>] [--channel chrome]
   The real App on its first launch (fresh localStorage, Free account, no projects):
   skips the setup, steps the walkthrough to its Profile step and screenshots the
   window. It also prints whether the card's Next button lies fully inside it. */
import "../scripts/noBrowser.mjs";
import { mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const option = (name, fallback) => args.includes(name) ? args[args.indexOf(name) + 1] : fallback;
const out = resolve(option("--out", resolve(homedir(), "Documents/brindle-design-docs/walkthrough")));
const name = option("--name", "walkthrough");
const [width, height] = option("--size", "720x480").split("x").map(Number);
const theme = option("--theme", "light");
const step = option("--step", "profile");

const server = await createServer({ root: resolve(here, ".."), configFile: resolve(here, "..", "vite.config.ts"), logLevel: "warn", server: { port: 4196, strictPort: false, host: "127.0.0.1", open: false } });
await server.listen();
let browser;
try {
  browser = await chromium.launch({ ...(args.includes("--channel") ? { channel: option("--channel") } : {}) });
  const context = await browser.newContext({ viewport: { width, height }, colorScheme: theme });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto(`${server.resolvedUrls.local[0]}shots/walkthrough.html?theme=${theme}`);
  await page.waitForSelector("html[data-ready]");
  await page.getByRole("button", { name: "Skip for now" }).click();
  const walkthrough = page.getByTestId("walkthrough");
  await walkthrough.waitFor();
  // Next until the wanted step; a Next the window cuts off is still clicked (the DOM sees it).
  while (await walkthrough.getAttribute("data-step") !== step) {
    await walkthrough.getByRole("button", { name: "Next" }).dispatchEvent("click");
    await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  }
  await page.evaluate(() => document.fonts.ready);
  await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  // The highlight eases to its control: screenshot it where it lands.
  await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished)));
  await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  if (errors.length) throw new Error(errors.join("\n"));
  const next = await walkthrough.getByRole("button", { name: "Next" }).boundingBox();
  const inside = !!next && next.x >= 0 && next.y >= 0 && next.x + next.width <= width && next.y + next.height <= height;
  mkdirSync(out, { recursive: true });
  await page.screenshot({ path: resolve(out, `${name}.png`) });
  console.log(`${name}.png ${width}x${height} ${theme}, step ${step}: Next at ${JSON.stringify(next)}, ${inside ? "fully on screen" : "cut off"}`);
} finally {
  await browser?.close();
  await server.close();
}
