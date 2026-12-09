/* The tidy-notes story's frames, dev only: native-conversation-shots.mjs --scene story plays the
   story scene (native-conversation.html?f=story, shots/native-story.tsx) step by step in a real browser.
   For each theme it writes, in a new folder <out>/<theme>-frames-XXXXXX, the frames NNNN.png and
   frames.txt (an ffmpeg concat list, each frame with how long it shows), and the key states as
   <out>/<theme>-1-lead.png, -2-worker.png, -3-task.png, and the lead's reply mid-stream as -stream-1.png (inside
   its `code` span) and -stream-2.png (just after it closes). The story plays in the GIF's layout
   (&size=gif): a 1000x700 shot, each of its five steps captioned above the frame.
   --scene bubbles does the same for the bubble prototype (&bubbles=1, native-bubbles.css): the worker's
   chat opened, then its Task bubble, with key states <out>/<theme>-bubbles-1-worker.png and
   -2-task.png, and <out>/<theme>-rows-vs-bubbles.png: the worker's chat in each style, side by side.
   --scene bubbles2 is the second round (&bubbles=pill|chat|named, native-bubbles-v2.css): the rows beside
   each design in <out>/<theme>-rows-vs-bubbles.png, the same with the Task message opened in
   <out>/<theme>-task-expanded.png and <out>/<theme>-<design>-task.png, and the GIF frames of
   --favourite pill|chat|named (default pill).
   --scene bubbles3 is the third round (&bubbles=round|bare|rail|light, native-bubbles-v3.css): the Pill
   beside four calmer takes on it in <out>/<theme>-pill-vs-calmer.png, the same with the Task message
   opened in <out>/<theme>-task-expanded.png and <out>/<theme>-<take>-task.png, the Pill with its filled
   shapes outlined in <out>/<theme>-pill-outlined.png, and the GIF frames of --favourite (default light).
   Then, for the story's frames.txt (already 1000 wide; a 1 fps contact sheet with fps=1,scale=500:-1,tile=4x7):
     ffmpeg -f concat -safe 0 -i <frames>/frames.txt -vf "fps=25,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=none" <name>.gif
   and for the others':
     ffmpeg -f concat -safe 0 -i <frames>/frames.txt -vf "fps=20,scale=1080:-1:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=none" <name>.gif */

import { copyFileSync, mkdtempSync, rmdirSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";

/* A pointer drawn over the page, so the clicks read in the GIF; it takes no clicks itself. `size` px
   square; its tip is at (3, 2) of the 22-unit drawing. */
const pointer = (size) => `<svg width="${size}" height="${size}" viewBox="0 0 22 22"><path d="M3 2 L3 18 L7.5 14 L10.5 20.5 L13 19.4 L10.1 13 L16 13 Z" fill="#111" stroke="#fff" stroke-width="1.4" stroke-linejoin="round"/></svg>`;

/* The story page in a fresh context, with what a capture needs to play it and record frames into
   `dir` (a new folder: nothing that was there before is cleared). `gif`: the GIF's layout (&size=gif),
   a 1000-wide frame under its caption strip, recorded whole (#shot) with a larger pointer. */
async function open(browser, base, out, theme, prefix, query = "", scale = 1, { gif = false } = {}) {
  const dir = mkdtempSync(resolve(out, `${prefix}-frames-`));
  const viewport = gif ? { width: 1000, height: 700 } : { width: 1440, height: 900 };
  const ctx = await browser.newContext({ viewport, colorScheme: theme, deviceScaleFactor: scale });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => console.log("pageerror", e.message));
  await page.goto(`${base}/shots/native-conversation.html?theme=${theme}&f=story${query}${gif ? "&size=gif" : ""}`);
  await page.waitForSelector("html[data-ready]");
  const size = gif ? 34 : 22;
  const tip = { x: (3 * size) / 22, y: (2 * size) / 22 };
  await page.evaluate(([svg, x, y]) => {
    const p = document.createElement("div");
    p.id = "pointer";
    p.innerHTML = svg;
    Object.assign(p.style, { position: "fixed", left: `${x}px`, top: `${y}px`, zIndex: 99, pointerEvents: "none" });
    document.body.append(p);
  }, [pointer(size), viewport.width * 0.76, viewport.height * 0.78]);

  const list = [];
  let n = 0;
  const settle = () => page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  /* One frame, shown for `seconds`; a key frame is also copied to <out>/<prefix>-<key>.png. */
  const snap = async (seconds, key) => {
    await settle();
    const file = resolve(dir, `${String(n++).padStart(4, "0")}.png`);
    await page.locator(gif ? "#shot" : "#frame").screenshot({ path: file });
    list.push(`file '${file}'`, `duration ${seconds}`);
    if (key) copyFileSync(file, resolve(out, `${prefix}-${key}.png`));
    return file;
  };
  const story = (fn, ...a) => page.evaluate(([fn, a]) => window.story[fn](...a), [fn, a]);
  /* Glide the pointer's tip to an element's centre (or a point {x, y}) over a few frames; returns where
     it landed. */
  const glide = async (target, frames = 6) => {
    const box = "x" in target ? null : await target.boundingBox();
    const to = box ? { x: box.x + Math.min(box.width / 2, 120), y: box.y + box.height / 2 } : target;
    const from = await page.evaluate(() => { const p = document.getElementById("pointer"); return { x: parseFloat(p.style.left), y: parseFloat(p.style.top) }; });
    from.x += tip.x;
    from.y += tip.y;
    for (let i = 1; i <= frames; i++) {
      const t = i / frames, e = t * t * (3 - 2 * t);
      await page.evaluate(([x, y]) => Object.assign(document.getElementById("pointer").style, { left: `${x}px`, top: `${y}px` }), [from.x + (to.x - from.x) * e - tip.x, from.y + (to.y - from.y) * e - tip.y]);
      await snap(0.04);
    }
    return to;
  };
  /* Glide to an element, then click it for real. */
  const pointTo = async (locator, frames = 6) => {
    const to = await glide(locator, frames);
    await page.mouse.click(to.x, to.y);
  };
  const toTop = () => page.evaluate(() => { document.querySelector("[data-testid=native-conversation] > div").scrollTop = 0; });
  /* Writes frames.txt (the last frame named again, as ffmpeg's concat wants) and closes the page;
     with no frames taken, it only removes the folder it made, which is still empty. */
  const finish = async () => {
    await ctx.close();
    if (n === 0) return void rmdirSync(dir);
    const frames = resolve(dir, "frames.txt");
    writeFileSync(frames, `${list.join("\n")}\nfile '${resolve(dir, `${String(n - 1).padStart(4, "0")}.png`)}'\n`);
    return frames;
  };
  return { page, ctx, snap, settle, story, glide, pointTo, toTop, finish };
}

/* The story's five steps, each named in the caption strip as it starts. */
const STEPS = [
  "You ask the lead",
  "The lead hands it to a worker; brindle's notes stay hidden",
  "1m 25s later: the result, credited to the worker",
  "Open the worker's chat",
  "brindle's messages are small pills; open the Task",
];

/* theme: "light" or "dark" (the caller checks); returns the frames.txt written. The GIF's layout
   (open's `gif`): each step captioned, the time jump before the result shown as a pause, the worker's
   row arriving with the hand-off, and each click hovered and marked. Key states hold about 2 s. */
export async function captureStory(browser, base, out, theme) {
  const { page, ctx, snap, settle, story, glide, toTop, finish } = await open(browser, base, out, theme, theme, "", 1, { gif: true });
  try {
    const texts = await page.evaluate(() => window.story.texts);
    const FADE = 4;
    const setCaption = (step, opacity) => page.evaluate(([text, n, o]) => {
      if (text !== null) {
        document.getElementById("caption-text").textContent = text;
        document.getElementById("caption-step").textContent = `${n} / 5`;
      }
      for (const id of ["caption-text", "caption-step"]) document.getElementById(id).style.opacity = String(o);
    }, [step === null ? null : STEPS[step], (step ?? 0) + 1, opacity]);
    const captionOut = async () => {
      for (let i = FADE - 1; i >= 0; i--) {
        await setCaption(null, i / FADE);
        await snap(0.05);
      }
    };
    const captionIn = async (step) => {
      for (let i = 1; i <= FADE; i++) {
        await setCaption(step, i / FADE);
        await snap(0.05);
      }
    };
    const caption = async (step) => {
      await captionOut();
      await captionIn(step);
    };
    // A row's background, set over the page's own (the rows have no hover or arrival style).
    const rowStyle = (id, style) => page.evaluate(([id, style]) => Object.assign(document.querySelector(`[data-row=${id}]`).style, style), [id, style]);
    const HOVER = "color-mix(in srgb, var(--ink) 8%, transparent)";
    // Hover an element (the pointer there, the real mouse over it), then click it with a ring at the tip.
    const hoverThenClick = async (locator, frames, hold, onHover = async () => {}) => {
      const to = await glide(locator, frames);
      await page.mouse.move(to.x, to.y);
      await onHover();
      await snap(hold);
      await page.evaluate(([x, y]) => {
        const r = document.createElement("div");
        r.id = "ring";
        Object.assign(r.style, { position: "fixed", left: `${x - 18}px`, top: `${y - 18}px`, width: "36px", height: "36px", borderRadius: "50%", border: "3px solid var(--pass)", zIndex: 98, pointerEvents: "none" });
        document.body.append(r);
      }, [to.x, to.y]);
      for (const [s, o] of [[0.5, 0.9], [0.8, 0.8], [1.1, 0.55], [1.4, 0.3]]) {
        await page.evaluate(([s, o]) => Object.assign(document.getElementById("ring").style, { transform: `scale(${s})`, opacity: String(o) }), [s, o]);
        await snap(0.05);
      }
      await page.evaluate(() => document.getElementById("ring").remove());
      await page.mouse.click(to.x, to.y);
    };
    // A reply streams a token (one delta of native-story.tsx's PIECE characters) a frame, after the
    // lead's n-th event; `keys` maps a length streamed to a key frame's name. No frame may show raw
    // markdown: a backtick or ** of a span still arriving is drawn as the span, never as the marks.
    const PIECE = 4;
    const streamIn = async (n, text, keys = new Map()) => {
      for (let k = PIECE; k < text.length + PIECE; k += PIECE) {
        await story("feed", n, text, k);
        await settle();
        const raw = await page.evaluate(() => /`|\*\*/.test(document.querySelector("[data-testid=native-conversation]").textContent));
        if (raw) throw new Error(`raw markdown on screen with ${k} characters of "${text.slice(0, 24)}…" streamed`);
        await snap(0.04, keys.get(k));
      }
    };

    // 1. You ask the lead: the person writes and sends.
    await setCaption(0, 0);
    await snap(0.3);
    await captionIn(0);
    await snap(0.9);
    const box = await glide(page.locator("textarea"), 8);
    await page.mouse.click(box.x, box.y);
    for (let i = 0; i < texts.ASK.length; i += 3) {
      await page.keyboard.type(texts.ASK.slice(i, i + 3));
      await snap(0.05);
    }
    await snap(1.0);
    await page.keyboard.press("Enter");
    await story("feed", 1);
    await snap(0.3);
    // The pointer steps off the message box, so it hides no words while the chat plays.
    await glide({ x: box.x + 520, y: box.y - 80 }, 5);
    await snap(0.5);

    // 2. The lead hands it to a worker: the developer's row arrives in the sidebar, lit, as the hand-off
    // streams; brindle's notes to the lead stay out of the chat.
    await caption(1);
    await story("feed", 3);
    await settle();
    await rowStyle("dev2", { opacity: "0", transform: "translateY(-6px)", background: "color-mix(in srgb, var(--pass) 16%, transparent)" });
    for (let i = 1; i <= 6; i++) {
      await rowStyle("dev2", { opacity: String(i / 6), transform: `translateY(${-6 + i}px)` });
      await snap(0.05);
    }
    await snap(0.6);
    const opens = texts.HANDED.indexOf("`"), closes = texts.HANDED.indexOf("`", opens + 1);
    const token = (k) => Math.ceil(k / PIECE) * PIECE;
    await streamIn(3, texts.HANDED, new Map([[token(opens + 8), "stream-1"], [token(closes + 8), "stream-2"]]));
    await story("feed", 5);
    await snap(2.0);
    for (let i = 3; i >= 0; i--) {
      await rowStyle("dev2", { background: `color-mix(in srgb, var(--pass) ${i * 4}%, transparent)` });
      await snap(0.05);
    }
    await rowStyle("dev2", { background: "" });

    // 3. Time passes: the caption fades and the chat rests while the worker works (brindle's note that it
    // started and its question come and go behind the scenes); then the result, credited to the worker.
    await captionOut();
    await story("feed", 8);
    await snap(0.6);
    await story("feed", 12);
    await snap(0.6);
    await captionIn(2);
    await snap(0.7);
    await story("feed", 15);
    await snap(0.8);
    await streamIn(15, texts.RESULT);
    await story("feed", 17);
    await story("feed", 20);
    await snap(2.2, "1-lead");

    // 4. Open the worker's chat: hover its row, click.
    await caption(3);
    await snap(0.4);
    await hoverThenClick(page.locator("[data-row=dev2]"), 12, 0.9, () => rowStyle("dev2", { background: HOVER }));
    await rowStyle("dev2", { background: "" });
    await settle();
    await toTop();
    await snap(2.0, "2-worker");

    // 5. brindle's messages are soft pills; the Task pill opens in place to the whole task.
    await caption(4);
    await snap(1.2);
    const task = page.locator("[data-testid=native-conversation] details summary").first();
    await hoverThenClick(task, 10, 0.5);
    await settle();
    await toTop();
    await snap(0.2);
    const sum = await task.boundingBox();
    await glide({ x: sum.x + sum.width - 120, y: sum.y + sum.height / 2 }, 5);
    await snap(2.4, "3-task");
    await snap(0.3);
    return await finish();
  } catch (e) {
    await ctx.close();
    throw e;
  }
}

/* The worker's chat as it opens, in one style (`query` picks it: "" for the rows as merged, &bubbles=…
   for a bubble design), cropped to the conversation's column: the header's name, the column and, at the
   full 900, the message box. `task`: with its Task message opened. */
async function workerStill(browser, base, out, theme, name, query, { task = false, height = 900 } = {}) {
  const { page, story, settle, toTop, finish } = await open(browser, base, out, theme, `${theme}-${name}-still`, query, 2);
  await story("feed", 20);
  await story("open", "dev2");
  await page.evaluate(() => document.getElementById("pointer").remove());
  await settle();
  if (task) await page.locator("[data-testid=brindle-line] summary").first().click();
  await settle();
  await toTop();
  const png = (await page.screenshot({ clip: { x: 470, y: 0, width: 800, height } })).toString("base64");
  await finish();
  return png;
}

/* Stills side by side, each under its title (and a line on what it is), `columns` to a row. */
async function sheet(browser, theme, file, cards, columns = cards.length) {
  const ctx = await browser.newContext({ viewport: { width: 824 * columns + 72, height: 1000 }, colorScheme: theme, deviceScaleFactor: 2 });
  try {
    const page = await ctx.newPage();
    const dark = theme === "dark";
    const card = ([title, png, note]) => `<figure><figcaption>${title}${note ? `<small>${note}</small>` : ""}</figcaption><img src="data:image/png;base64,${png}"></figure>`;
    await page.setContent(`<body style="margin:0;background:${dark ? "#050807" : "#dfe4e3"};font:500 15px/1.4 Inter,system-ui,sans-serif;color:${dark ? "#dfe7e3" : "#1d2724"}">
      <div id="sheet" style="display:grid;grid-template-columns:repeat(${columns},800px);gap:28px 24px;padding:24px;width:fit-content">${cards.map(card).join("")}</div>
      <style>figure{margin:0}figcaption{margin:0 0 10px 2px}small{margin-left:10px;font-weight:400;font-size:13.5px;color:${dark ? "#93a39b" : "#4c615e"}}img{display:block;width:800px;border-radius:10px;box-shadow:0 0 0 1px rgba(0,0,0,.08)}</style></body>`);
    await page.locator("#sheet").screenshot({ path: file });
  } finally {
    await ctx.close();
  }
}

/* A bubble version's GIF frames: from the lead, open the worker's chat, then its Task bubble.
   Returns the frames.txt written. */
async function bubbleFrames(browser, base, out, theme, prefix, query, keys = []) {
  const { page, ctx, snap, settle, story, pointTo, toTop, finish } = await open(browser, base, out, theme, prefix, query);
  try {
    await story("feed", 20);
    await snap(1.2);
    await pointTo(page.locator("[data-row=dev2]"), 10);
    await settle();
    await toTop();
    await snap(1.8, keys[0]);
    await pointTo(page.locator("[data-testid=brindle-line] summary").first(), 10);
    await toTop();
    await snap(2, keys[1]);
    return await finish();
  } catch (e) {
    await ctx.close();
    throw e;
  }
}

/* The bubble prototype: the worker's chat in each style side by side, and the bubble version's GIF frames. */
export async function captureBubbles(browser, base, out, theme) {
  const rows = await workerStill(browser, base, out, theme, "rows", "");
  const bubbles = await workerStill(browser, base, out, theme, "bubbles", "&bubbles=1");
  await sheet(browser, theme, resolve(out, `${theme}-rows-vs-bubbles.png`), [["Rows (as merged)", rows], ["Bubbles (prototype)", bubbles]]);
  return bubbleFrames(browser, base, out, theme, `${theme}-bubbles`, "&bubbles=1", ["1-worker", "2-task"]);
}

/* The second round's bubble designs (native-bubbles-v2.css), each named in the stills. */
const DESIGNS = [
  ["pill", "A · Pill", "the braid and the words in one soft chip"],
  ["chat", "B · Chat bubble", "the person's bubble mirrored, brindle's avatar beside it"],
  ["named", "C · Named bubble", "today's “● brindle”, the words in a pill"],
];

/* The second round: the worker's chat as rows and as each design, two to a row, in
   <theme>-rows-vs-bubbles.png; the same with the Task message opened in <theme>-task-expanded.png and,
   per design, <theme>-<design>-task.png; and the favourite's GIF frames. Returns the frames.txt written. */
export async function captureBubblesV2(browser, base, out, theme, favourite) {
  if (!DESIGNS.some(([id]) => id === favourite)) throw new Error(`--favourite takes ${DESIGNS.map(([id]) => id).join(", ")}`);
  const styles = [["rows", "", "Rows (today)", "as merged"], ...DESIGNS.map(([id, title, note]) => [id, `&bubbles=${id}`, title, note])];
  const closed = [], opened = [];
  for (const [id, query, title, note] of styles) {
    closed.push([title, await workerStill(browser, base, out, theme, id, query, { height: 520 }), note]);
    const task = await workerStill(browser, base, out, theme, `${id}-task`, query, { task: true });
    opened.push([title, task, note]);
    if (id !== "rows") writeFileSync(resolve(out, `${theme}-${id}-task.png`), Buffer.from(task, "base64"));
  }
  await sheet(browser, theme, resolve(out, `${theme}-rows-vs-bubbles.png`), closed, 2);
  await sheet(browser, theme, resolve(out, `${theme}-task-expanded.png`), opened, 2);
  return bubbleFrames(browser, base, out, theme, `${theme}-${favourite}`, `&bubbles=${favourite}`);
}

/* The rows against two calmer takes, one picture each, to read one at a time: for rows (as merged), a1
   (&bubbles=round) and a4 (&bubbles=light), <out>/<style>-collapsed.png (the worker's chat as it opens) and
   <out>/<style>-task-open.png (its Task message opened). Each is the conversation's column and message box
   with a margin, under the header, cropped the same in all six so they line up. `styles` picks others as
   [id, query]: [["a4", ""]] is the real components alone, now that A4 is built. Returns the files written. */
export async function captureCompare(browser, base, out, theme, styles = [["rows", ""], ["a1", "&bubbles=round"], ["a4", "&bubbles=light"]]) {
  const files = [];
  for (const [id, query] of styles) {
    for (const task of [false, true]) {
      const { page, story, settle, toTop, finish } = await open(browser, base, out, theme, `${theme}-${id}-compare`, query, 2);
      await story("feed", 20);
      await story("open", "dev2");
      await page.evaluate(() => document.getElementById("pointer").remove());
      await settle();
      if (task) await page.locator("[data-testid=brindle-line] summary").first().click();
      await settle();
      await toTop();
      const clip = await page.evaluate(() => {
        const scroller = document.querySelector("[data-testid=native-conversation] > div").getBoundingClientRect();
        const col = document.querySelector("[data-testid=native-conversation] > div > div").getBoundingClientRect();
        const box = document.querySelector("textarea").closest("form, [data-testid=composer]") ?? document.querySelector("textarea").parentElement;
        const b = box.getBoundingClientRect();
        const left = Math.min(col.left, b.left) - 24, right = Math.max(col.right, b.right) + 24;
        return { x: left, y: scroller.top, width: right - left, height: innerHeight - scroller.top };
      });
      const file = resolve(out, `${id}-${task ? "task-open" : "collapsed"}.png`);
      await page.screenshot({ path: file, clip });
      await finish();
      files.push(file);
    }
  }
  return files.join("\n");
}

/* The third round's calmer takes on the Pill (native-bubbles-v3.css), each named in the stills. */
const CALMER = [
  ["round", "A1 · One card a round", "brindle's message heads that round's steps card"],
  ["bare", "A2 · No fill", "the braid and the words; the steps cards are the only fill"],
  ["rail", "A3 · Rail", "brindle's events on one thin line: the braid once, then dots"],
  ["light", "A4 · Light steps", "the pill keeps its fill; the steps are a quiet line over the worker's words"],
];

/* The third round: the Pill beside each calmer take, three to a row, in <theme>-pill-vs-calmer.png; the
   same with the Task message opened in <theme>-task-expanded.png and, per take, <theme>-<take>-task.png;
   the Pill with its filled shapes outlined in <theme>-pill-outlined.png (the diagnosis's picture); and
   the favourite's GIF frames. Returns the frames.txt written. */
export async function captureBubblesV3(browser, base, out, theme, favourite) {
  if (!CALMER.some(([id]) => id === favourite)) throw new Error(`--favourite takes ${CALMER.map(([id]) => id).join(", ")}`);
  const styles = [["pill", "A · Pill", "as picked"], ...CALMER];
  const closed = [], opened = [];
  for (const [id, title, note] of styles) {
    closed.push([title, await workerStill(browser, base, out, theme, id, `&bubbles=${id}`, { height: 520 }), note]);
    const task = await workerStill(browser, base, out, theme, `${id}-task`, `&bubbles=${id}`, { task: true });
    opened.push([title, task, note]);
    if (id !== "pill") writeFileSync(resolve(out, `${theme}-${id}-task.png`), Buffer.from(task, "base64"));
  }
  await sheet(browser, theme, resolve(out, `${theme}-pill-vs-calmer.png`), closed, 3);
  await sheet(browser, theme, resolve(out, `${theme}-task-expanded.png`), opened, 3);
  const outlined = await workerStill(browser, base, out, theme, "pill-outlined", "&bubbles=pill&outline=1", { height: 520 });
  writeFileSync(resolve(out, `${theme}-pill-outlined.png`), Buffer.from(outlined, "base64"));
  return bubbleFrames(browser, base, out, theme, `${theme}-${favourite}`, `&bubbles=${favourite}`);
}
