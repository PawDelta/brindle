#!/usr/bin/env node
/* Frames for the tidy-notes GIF, dev only: the drawn session view's story page (shots/native-story.tsx)
   played step by step in a real browser:
     node shots/native-story-gif.mjs --out <dir> [--theme light,dark] [--channel chrome]
   Writes <out>/<theme>/NNNN.png, <out>/<theme>/frames.txt (an ffmpeg concat list, each frame with
   how long it shows) and the key states as <out>/<theme>-1-lead.png, -2-worker.png, -3-task.png.
   Then, for each theme:
     ffmpeg -f concat -i <out>/<theme>/frames.txt -vf "fps=20,scale=1080:-1:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse" tidy-notes-<theme>.gif */

import "../scripts/noBrowser.mjs";
import { copyFileSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const option = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const out = resolve(option("--out", "native-story-out"));
const themes = option("--theme", "light,dark").split(",");

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4209, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(args.includes("--channel") ? { channel: option("--channel") } : {});

/* A pointer drawn over the page, so the clicks read in the GIF; it takes no clicks itself. */
const POINTER = `<svg width="22" height="22" viewBox="0 0 22 22"><path d="M3 2 L3 18 L7.5 14 L10.5 20.5 L13 19.4 L10.1 13 L16 13 Z" fill="#111" stroke="#fff" stroke-width="1.4" stroke-linejoin="round"/></svg>`;

async function play(theme) {
  const dir = resolve(out, theme);
  rmSync(dir, { recursive: true, force: true });
  mkdirSync(dir, { recursive: true });
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: theme, deviceScaleFactor: 1 });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => console.log("pageerror", e.message));
  await page.goto(`${base}/shots/native-story.html?theme=${theme}`);
  await page.waitForSelector("html[data-ready]");
  await page.evaluate((svg) => {
    const p = document.createElement("div");
    p.id = "pointer";
    p.innerHTML = svg;
    Object.assign(p.style, { position: "fixed", left: "1100px", top: "700px", zIndex: 99, pointerEvents: "none" });
    document.body.append(p);
  }, POINTER);

  const list = [];
  let n = 0;
  const settle = () => page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  /* One frame, shown for `seconds`. */
  const snap = async (seconds, key) => {
    await settle();
    const file = resolve(dir, `${String(n++).padStart(4, "0")}.png`);
    await page.locator("#frame").screenshot({ path: file });
    list.push(`file '${file}'`, `duration ${seconds}`);
    if (key) copyFileSync(file, resolve(out, `${theme}-${key}.png`));
  };
  const story = (fn, ...a) => page.evaluate(([fn, a]) => window.story[fn](...a), [fn, a]);
  /* Glide the pointer to an element's centre over a few frames, then click it for real. */
  const pointTo = async (locator, frames = 6) => {
    const box = await locator.boundingBox();
    const to = { x: box.x + Math.min(box.width / 2, 120), y: box.y + box.height / 2 };
    const from = await page.evaluate(() => { const p = document.getElementById("pointer"); return { x: parseFloat(p.style.left), y: parseFloat(p.style.top) }; });
    for (let i = 1; i <= frames; i++) {
      const t = i / frames, e = t * t * (3 - 2 * t);
      await page.evaluate(([x, y]) => Object.assign(document.getElementById("pointer").style, { left: `${x}px`, top: `${y}px` }), [from.x + (to.x - from.x) * e, from.y + (to.y - from.y) * e]);
      await snap(0.04);
    }
    await page.mouse.click(to.x, to.y);
  };
  const texts = await page.evaluate(() => window.story.texts);

  // 1. The lead: the person writes and sends; the lead's reply streams; the worker's result lands.
  await snap(0.8);
  await pointTo(page.locator("textarea"));
  for (let i = 0; i < texts.ASK.length; i += 3) {
    await page.keyboard.type(texts.ASK.slice(i, i + 3));
    await snap(0.05);
  }
  await snap(0.5);
  await page.keyboard.press("Enter");
  await story("feed", 1);
  await snap(0.5);
  await story("feed", 3);
  await snap(0.6);
  for (let k = 8; k < texts.HANDED.length + 8; k += 8) {
    await story("feed", 3, texts.HANDED, k);
    await snap(0.07);
  }
  await story("feed", 5);
  await snap(1.2);
  // brindle's note that the worker started and the worker's question come and go behind the scenes.
  await story("feed", 8);
  await snap(0.3);
  await story("feed", 12);
  await snap(0.8);
  await story("feed", 15);
  await snap(0.6);
  await story("feed", 17);
  await snap(0.3);
  await story("feed", 20);
  await snap(1.8, "1-lead");

  // 2. The worker's chat: brindle's messages are one quiet line each.
  await pointTo(page.locator("[data-row=dev2]"), 8);
  await settle();
  await page.evaluate(() => { const s = document.querySelector("[data-testid=native-conversation] > div"); s.scrollTop = 0; });
  await snap(1.8, "2-worker");

  // 3. The task line opens to the whole task.
  const task = page.locator("[data-testid=native-conversation] details summary").first();
  await pointTo(task, 8);
  await snap(1.8, "3-task");
  await snap(0.6);

  writeFileSync(resolve(dir, "frames.txt"), `${list.join("\n")}\nfile '${resolve(dir, `${String(n - 1).padStart(4, "0")}.png`)}'\n`);
  console.log(resolve(dir, "frames.txt"));
  await ctx.close();
}

try {
  for (const theme of themes) await play(theme);
} finally {
  await browser.close();
  await server.close();
}
