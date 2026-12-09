#!/usr/bin/env node
/* A demo GIF and MP4 of a drawn (native) session running, in the real app window (dev only):
     node shots/session-demo-capture.mjs --theme dark --out shots/out/demo
   Plays the preview scene session-native-demo (shots/preview.tsx, events in shots/sessionDemo.ts): the full
   app layout over the fake daemon, 1440x900, with the lead's events arriving over time: the person's prompt,
   the reply streaming, tool steps, a worker starting, a finished turn. Frames and frames.txt (an ffmpeg
   concat list) go into a new folder <out>/<theme>-session-frames-XXXXXX; ffmpeg then writes
   <out>/drawn-session-app-<theme>.gif and .mp4. Needs ffmpeg on PATH. */

import "../scripts/noBrowser.mjs";
import { execFileSync } from "node:child_process";
import { copyFileSync, mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const option = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const theme = option("--theme", "dark");
if (theme !== "light" && theme !== "dark") {
  console.error("--theme takes light or dark");
  process.exit(2);
}
const out = resolve(option("--out", "shots/out/demo"));
mkdirSync(out, { recursive: true });
const dir = mkdtempSync(resolve(out, `${theme}-session-frames-`));

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4209, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(args.includes("--channel") ? { channel: option("--channel") } : {});
try {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: theme, deviceScaleFactor: 1 });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => console.log("pageerror", e.message));
  await page.goto(`${base}/shots/preview.html?scene=session-native-demo&theme=${theme}`);
  await page.waitForSelector("html[data-ready]");

  const list = [];
  let n = 0;
  let total = 0;
  const settle = () => page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  /* One frame, shown for `seconds`. */
  const snap = async (seconds) => {
    await settle();
    const file = resolve(dir, `${String(n++).padStart(4, "0")}.png`);
    await page.screenshot({ path: file });
    list.push(`file '${file}'`, `duration ${seconds}`);
    total += seconds;
    return file;
  };
  const demo = (fn, ...a) => page.evaluate(([fn, a]) => window.demo[fn](...a), [fn, a]);
  const events = await page.evaluate(() => window.demo.events);
  const texts = await page.evaluate(() => window.demo.texts);
  const workerAfter = await page.evaluate(() => window.demo.workerAfter);

  // The pane as it opens: nothing said yet.
  await snap(1.2);

  // The person types the prompt into the message box and sends it.
  const box = page.locator("textarea").first();
  await box.click();
  for (let i = 0; i < texts.ask.length; i += 5) {
    await page.keyboard.type(texts.ask.slice(i, i + 5));
    await snap(0.06);
  }
  await snap(0.8);
  await box.fill("");
  await demo("feed", 1);
  await snap(0.9);

  // Each later event arrives in turn; a reply streams in pieces first.
  // A multiple of the stream's piece size (sessionDemo.ts), so no frame ends on half a piece.
  const STEP = 10;
  for (let i = 2; i <= events.length; i++) {
    const ev = events[i - 1];
    if (ev.type === "assistant") {
      const len = await page.evaluate((k) => window.demo.replyLength(k), i);
      for (let k = STEP; k < len; k += STEP) {
        await demo("feed", i - 1, k);
        await snap(0.05);
      }
    }
    await demo("feed", i);
    if (i === workerAfter) {
      await snap(0.7);
      await page.evaluate(() => window.demo.startWorker());
      await snap(1.4);
      continue;
    }
    await snap(ev.type === "tool_call" ? 0.6 : ev.type === "assistant" ? 0.7 : 0.45);
  }
  await snap(2.5);
  copyFileSync(resolve(dir, `${String(n - 1).padStart(4, "0")}.png`), resolve(out, `drawn-session-app-${theme}-last.png`));
  await ctx.close();
  writeFileSync(resolve(dir, "frames.txt"), `${list.join("\n")}\nfile '${resolve(dir, `${String(n - 1).padStart(4, "0")}.png`)}'\n`);
  console.log(`${n} frames, ${total.toFixed(1)} s`);

  const frames = resolve(dir, "frames.txt");
  const gif = resolve(out, `drawn-session-app-${theme}.gif`);
  const mp4 = resolve(out, `drawn-session-app-${theme}.mp4`);
  execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", frames, "-vf", "fps=12,scale=1200:-1:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=none", gif]);
  execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", frames, "-vf", "fps=30,format=yuv420p", "-c:v", "libx264", "-crf", "18", "-movflags", "+faststart", mp4]);
  console.log(gif);
  console.log(mp4);
} finally {
  await browser.close();
  await server.close();
}
