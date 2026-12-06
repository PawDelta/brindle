#!/usr/bin/env node
/* The drawn session view's conversation (shots/native-conversation.tsx) on its fixture logs, dev only:
     node shots/native-conversation-shots.mjs --out <dir> [--scene lead,long] [--channel chrome]
   Each scene in light and dark as <scene>-<theme>.png, to set beside the round-3 design's renders.
     --notes cards,line,turn,chip   each scene once per way of condensing brindle's notes (Native/notes.ts),
                                    as <scene>-<notes>-<theme>.png
     --column                       only the conversation's column down to its last turn, not the whole frame
     --page <file.html>             after the shots, <out>/index.html: that page with its <img src="x.png">
                                    of this run inlined, so it opens anywhere as one file
     --theme light|dark|light,dark  only these themes (default both)
     --scene story                  the tidy-notes story's GIF frames instead of a still (native-story-capture.mjs)
     --scene bubbles                the worker's chat with brindle's messages as bubbles (a prototype): rows vs
                                    bubbles side by side, and the bubble version's GIF frames
     --scene bubbles2               the second round: the rows beside three bubble designs, each with its Task
                                    opened, and the GIF frames of --favourite pill|chat|named (default pill)
     --scene bubbles3               the third round: the Pill beside four calmer takes on it, each with its Task
                                    opened, and the GIF frames of --favourite round|bare|rail|light (default light)
     --scene compare                the rows, A1 (round) and A4 (light), one picture each: <style>-collapsed.png and
                                    <style>-task-open.png for rows, a1 and a4, cropped to the column alike
     --scene built                  A4 as built, from the real components with no prototype styles, cropped as
                                    compare does: a4-collapsed.png and a4-task-open.png */

import "../scripts/noBrowser.mjs";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";
import { captureBubbles, captureBubblesV2, captureBubblesV3, captureCompare, captureStory } from "./native-story-capture.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const option = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const THEMES = option("--theme", "light,dark").split(",");
if (!THEMES.every((t) => t === "light" || t === "dark")) {
  console.error("--theme takes light, dark or light,dark");
  process.exit(2);
}
const out = resolve(option("--out", "native-conversation-out"));
mkdirSync(out, { recursive: true });

const SCENES = (option("--scene", "") || "waiting,working,error,stopped,long,lead").split(",");
const STORY = SCENES.includes("story");
const BUBBLES = SCENES.includes("bubbles");
const BUBBLES2 = SCENES.includes("bubbles2");
const BUBBLES3 = SCENES.includes("bubbles3");
const COMPARE = SCENES.includes("compare");
const BUILT = SCENES.includes("built");
const STILLS = SCENES.filter((s) => s !== "story" && s !== "compare" && s !== "built" && !s.startsWith("bubbles"));
const NOTES = option("--notes", "").split(",");
const column = args.includes("--column");

const server = await createServer({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  server: { port: 4208, strictPort: false, host: "127.0.0.1", open: false },
});
await server.listen();
const base = server.resolvedUrls.local[0].replace(/\/$/, "");
const browser = await chromium.launch(args.includes("--channel") ? { channel: option("--channel") } : {});
try {
  for (const theme of THEMES) {
    if (STORY) console.log(await captureStory(browser, base, out, theme));
    if (BUBBLES) console.log(await captureBubbles(browser, base, out, theme));
    if (BUBBLES2) console.log(await captureBubblesV2(browser, base, out, theme, option("--favourite", "pill")));
    if (BUBBLES3) console.log(await captureBubblesV3(browser, base, out, theme, option("--favourite", "light")));
    if (COMPARE) console.log(await captureCompare(browser, base, out, theme));
    if (BUILT) console.log(await captureCompare(browser, base, out, theme, [["a4", ""]]));
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 960 }, colorScheme: theme, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => console.log("pageerror", e.message));
    for (const scene of STILLS) {
      for (const notes of NOTES) {
        await page.goto(`${base}/shots/native-conversation.html?theme=${theme}&f=${scene}${notes ? `&notes=${notes}` : ""}`);
        await page.waitForSelector("html[data-ready]");
        await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
        const file = resolve(out, `${[scene, notes, theme].filter(Boolean).join("-")}.png`);
        if (column) {
          // The column and a margin around it, from the frame's top to just under the last turn.
          const clip = await page.evaluate(() => {
            const col = document.querySelector("[data-testid=native-conversation] > div > div").getBoundingClientRect();
            const foot = Math.max(...Array.from(document.querySelectorAll("[data-testid=turn], [data-activity]"), (el) => el.getBoundingClientRect().bottom));
            return { x: col.left - 24, y: col.top, width: col.width + 48, height: foot - col.top + 32 };
          });
          await page.screenshot({ path: file, clip });
        } else await page.locator("#frame").screenshot({ path: file });
        console.log(file);
      }
    }
    await ctx.close();
  }
  if (args.includes("--page")) {
    const html = readFileSync(resolve(option("--page")), "utf8").replace(/src="([\w.-]+\.png)"/g, (_, name) => `src="data:image/png;base64,${readFileSync(resolve(out, name)).toString("base64")}"`);
    writeFileSync(resolve(out, "index.html"), html);
    console.log(resolve(out, "index.html"));
  }
} finally {
  await browser.close();
  await server.close();
}
