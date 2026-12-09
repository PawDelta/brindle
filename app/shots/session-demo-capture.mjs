#!/usr/bin/env node
/* A clip of a drawn (native) session running, cut for an X post (dev only):
     node shots/session-demo-capture.mjs --theme dark --out shots/out/demo
   Plays the preview scene session-native-demo (shots/preview.tsx, events in shots/sessionDemo.ts): the real app
   over the fake daemon, with the lead's events arriving over time. The clip is 1280x720 (16:9), silent, so it
   explains itself: a caption bar above the app names each of five beats and holds it long enough to read, the
   frame is cropped to the conversation (the sidebar mostly out, dimmed), the newest step is outlined, and the
   prompt is typed into the message box. Frames and frames.txt (an ffmpeg concat list) go into a new folder
   <out>/<theme>-session-frames-XXXXXX; ffmpeg then writes <out>/drawn-session-x.gif and .mp4 (H.264 yuv420p).
   Needs ffmpeg on PATH. */

import "../scripts/noBrowser.mjs";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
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

/* Geometry: the page is 1300x600 CSS px at 1.2x (1560x720); the clip drops the left 280 px, mostly sidebar,
   leaving 1280x720 of which the top CAPTION px are the caption bar and the rest is the app. */
const SCALE = 1.2;
const VIEW = args.includes("--plain") ? { width: 1300, height: 820 } : { width: 1300, height: 600 };
/* --plain: the whole app, sidebar included, with no caption bar and no outlines (a small GIF for a post). */
const PLAIN = args.includes("--plain");
const CROP_X = PLAIN ? 0 : 280 / SCALE;
const CAPTION = PLAIN ? 0 : 72;
/* The beats: a caption and the event (1-based, see sessionDemo.ts) each runs up to. */
const BEATS = [
  { text: "Ask brindle to fix a failing test", upTo: 1 },
  { text: "It reads the code and runs the test", upTo: 8 },
  { text: "Finds the bug and fixes it", upTo: 13 },
  { text: "All 214 tests pass", upTo: 17 },
  { text: "A worker adds a regression test", upTo: 99 },
];
const HOLD = 5.2; // least seconds a beat is on screen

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
  const ctx = await browser.newContext({ viewport: VIEW, colorScheme: theme, deviceScaleFactor: SCALE });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => console.log("pageerror", e.message));
  await page.goto(`${base}/shots/preview.html?scene=session-native-demo&theme=${theme}`);
  await page.waitForSelector("html[data-ready]");

  // The caption bar, the app moved down under it, the sidebar dimmed, the newest step outlined.
  await page.addStyleTag({
    content: `
      html, body { overflow: hidden; }
      #root { position: fixed; left: 0; right: 0; bottom: 0; top: ${CAPTION}px; height: auto !important; }
      #cap { position: fixed; left: 0; right: 0; top: 0; height: ${CAPTION}px; z-index: 99999; box-sizing: border-box;
        display: flex; align-items: center; gap: 16px; padding: 0 28px 0 ${CROP_X + 28}px;
        background: #0c1512; border-bottom: 1px solid #24342d; color: #eef5f1;
        font: 600 29px/1.2 -apple-system, "SF Pro Display", "Inter", system-ui, sans-serif; letter-spacing: -0.01em; }
      #cap .n { flex: none; font: 600 14px/1 ui-monospace, "SF Mono", Menlo, monospace; color: #3ddc97; background: #12271f;
        border: 1px solid #1f4a39; border-radius: 999px; padding: 6px 11px; }
      #cap .t { transition: opacity .25s; }
      #cap .bar { position: absolute; left: ${CROP_X}px; right: 0; bottom: 0; height: 3px; display: flex; gap: 3px; }
      #cap .bar i { flex: 1; background: #1b2a24; }
      #cap .bar i.on { background: #3ddc97; }
      #sidebar-dim { transition: opacity .4s; }
      ${PLAIN ? "#cap { display: none; }" : ""}
      [data-hl] { outline: 2px solid #3ddc97; outline-offset: 3px; border-radius: 10px; box-shadow: 0 0 0 7px rgba(61,220,151,.14); transition: box-shadow .3s; }
    `,
  });
  await page.evaluate(([n, plain]) => {
    const cap = document.createElement("div");
    cap.id = "cap";
    cap.innerHTML = `<span class="n"></span><span class="t"></span><div class="bar">${"<i></i>".repeat(n)}</div>`;
    document.body.appendChild(cap);
    // The sidebar: the widest ancestor of a sidebar row that is still narrower than the main column.
    let el = document.elementFromPoint(100, 300);
    while (el && el.parentElement && el.parentElement.getBoundingClientRect().width < 400) el = el.parentElement;
    if (el && !plain) { el.id = "sidebar-dim"; el.style.opacity = "0.4"; }
  }, [BEATS.length, PLAIN]);

  const list = [];
  let n = 0;
  let total = 0;
  const settle = () => page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  const clip = PLAIN ? { x: 0, y: 0, width: VIEW.width, height: VIEW.height } : { x: CROP_X, y: 0, width: 1280 / SCALE, height: VIEW.height };
  /* One frame, shown for `seconds`. */
  const snap = async (seconds) => {
    await page.evaluate((x) => {
      const cap = document.getElementById("cap");
      cap.style.paddingLeft = `${x + 28}px`;
      cap.querySelector(".bar").style.left = `${x}px`;
    }, clip.x);
    await settle();
    const file = resolve(dir, `${String(n++).padStart(4, "0")}.png`);
    await page.screenshot({ path: file, clip });
    list.push(`file '${file}'`, `duration ${seconds}`);
    total += seconds;
    return file;
  };
  const demo = (fn, ...a) => page.evaluate(([fn, a]) => window.demo[fn](...a), [fn, a]);
  const events = await page.evaluate(() => window.demo.events);
  const texts = await page.evaluate(() => window.demo.texts);
  const workerAfter = await page.evaluate(() => window.demo.workerAfter);

  /* Outline what just arrived: the newest step, or the newest paragraph of a reply. */
  const highlight = (kind) =>
    PLAIN ? Promise.resolve() : page.evaluate((kind) => {
      document.querySelectorAll("[data-hl]").forEach((e) => e.removeAttribute("data-hl"));
      const turn = [...document.querySelectorAll('[data-testid="turn"]')].pop();
      if (!turn) return;
      const pick = kind === "step" ? [...turn.querySelectorAll('[data-testid="step"], [data-testid="reads"]')].pop() : [...turn.querySelectorAll("p")].pop();
      if (pick) pick.setAttribute("data-hl", "");
    }, kind);

  let beat = -1;
  let beatStart = 0;
  /* Move to beat i: pad the last one out to HOLD seconds, then show the new caption. */
  const enter = async (i) => {
    if (beat >= 0 && total - beatStart < HOLD) await snap(HOLD - (total - beatStart));
    beat = i;
    await page.evaluate(([i, text, count]) => {
      const cap = document.getElementById("cap");
      cap.querySelector(".n").textContent = `${i + 1} / ${count}`;
      cap.querySelector(".t").textContent = text;
      cap.querySelectorAll(".bar i").forEach((b, k) => b.classList.toggle("on", k <= i));
      const side = document.getElementById("sidebar-dim");
    }, [i, BEATS[i].text, BEATS.length]);
    beatStart = total;
  };
  const beatOf = (k) => BEATS.findIndex((b) => k <= b.upTo);

  // Beat 1: the pane as it opens, then the prompt typed into the message box and sent.
  await enter(0);
  await snap(1.0);
  const box = page.locator("textarea").first();
  await box.click();
  for (let i = 0; i < texts.ask.length; i += 3) {
    await page.keyboard.type(texts.ask.slice(i, i + 3));
    await snap(0.09);
  }
  await snap(1.0);
  await box.fill("");
  await demo("feed", 1);
  await highlight("reply");
  await snap(1.4);

  // Each later event arrives in turn; a reply streams in pieces first (the summary faster, being long).
  // A step is a multiple of the stream's piece size (sessionDemo.ts), so no frame ends on half a piece.
  for (let i = 2; i <= events.length; i++) {
    const b = beatOf(i);
    if (b !== beat) await enter(b);
    const ev = events[i - 1];
    if (ev.type === "assistant") {
      const len = await page.evaluate((k) => window.demo.replyLength(k), i);
      const step = len > 300 ? 20 : 5;
      for (let k = step; k < len; k += step) {
        await demo("feed", i - 1, k);
        await snap(len > 300 ? 0.1 : 0.07);
      }
    }
    await demo("feed", i);
    await highlight(ev.type === "assistant" ? "reply" : "step");
    // The worker starts out of view (its row joins the cropped sidebar); the summary below names it.
    if (i === workerAfter) await page.evaluate(() => window.demo.startWorker());
    await snap(ev.type === "tool_call" ? 0.8 : ev.type === "assistant" ? 1.0 : 0.6);
  }
  // The closing summary: outline the sentence that names the worker.
  if (!PLAIN) await page.evaluate(() => {
    document.querySelectorAll("[data-hl]").forEach((e) => e.removeAttribute("data-hl"));
    const p = [...document.querySelectorAll('[data-testid="turn"] p')].find((e) => /^Fixed\./.test(e.textContent));
    if (p) p.setAttribute("data-hl", "");
  });
  await enter(BEATS.length - 1); // pads the last beat
  await snap(2.0);
  await ctx.close();
  const last = resolve(dir, `${String(n - 1).padStart(4, "0")}.png`);
  writeFileSync(resolve(dir, "frames.txt"), `${list.join("\n")}\nfile '${last}'\n`);
  console.log(`${n} frames, ${total.toFixed(1)} s`);

  const frames = resolve(dir, "frames.txt");
  const gif = resolve(out, PLAIN ? "drawn-session-plain.gif" : "drawn-session-x.gif");
  const mp4 = resolve(out, PLAIN ? "drawn-session-plain.mp4" : "drawn-session-x.mp4");
  const size = PLAIN ? "scale=1040:-2:flags=lanczos" : "scale=1280:720:flags=lanczos";
  execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", frames, "-vf", `fps=30,${size},format=yuv420p`, "-c:v", "libx264", "-crf", "18", "-movflags", "+faststart", mp4]);
  // The GIF comes from the mp4 (constant frame rate) in two passes: a single split-and-palettegen graph over
  // the frame list buffered too few frames and dropped the clip's first 14 s.
  const palette = resolve(dir, "palette.png");
  execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-i", mp4, "-vf", "fps=10,palettegen=stats_mode=diff", palette]);
  execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-i", mp4, "-i", palette, "-lavfi", "fps=10[x];[x][1:v]paletteuse=dither=none", gif]);
  console.log(gif);
  console.log(mp4);
} finally {
  await browser.close();
  await server.close();
}
