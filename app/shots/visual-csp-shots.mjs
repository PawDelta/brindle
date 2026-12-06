#!/usr/bin/env node
/* Whether a visual shown through an iframe srcdoc keeps its own styles under the app window's
   Content-Security-Policy (dev only):
     node shots/visual-csp-shots.mjs --out <dir> [--engine webkit|chromium] page.html [...]
   A srcdoc frame inherits its parent's policy. Tauri's build adds a hash and a nonce to style-src
   when index.html holds an inline <style>, unless app.security.dangerousDisableAssetCspModification
   in tauri.conf.json names style-src; with either in style-src a browser ignores 'unsafe-inline',
   and the page's own <style> and style attributes are refused. Each page is taken in such a frame
   under the policy tauri.conf.json states, as written and with that hash and a nonce added.
   One sheet per page: <name>-csp.png. */

import "../scripts/noBrowser.mjs";
import { createHash } from "node:crypto";
import { mkdirSync, readFileSync } from "node:fs";
import { basename, dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "@playwright/test";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const flags = new Map();
const pages = [];
for (let i = 0; i < args.length; i++) {
  if (args[i].startsWith("--")) flags.set(args[i], args[++i]);
  else pages.push(resolve(args[i]));
}
const out = resolve(flags.get("--out"));
const engine = flags.get("--engine") === "chromium" ? chromium : webkit;
mkdirSync(out, { recursive: true });

const security = JSON.parse(readFileSync(resolve(here, "../src-tauri/tauri.conf.json"), "utf8")).app.security;
const stated = security.csp;
const kept = security.dangerousDisableAssetCspModification;
const inline = /<style>([\s\S]*?)<\/style>/.exec(readFileSync(resolve(here, "../index.html"), "utf8"))?.[1] ?? "";
const hash = createHash("sha256").update(inline).digest("base64");
const modified = stated.replace(/style-src [^;]*/, (sources) => `${sources} 'sha256-${hash}' 'nonce-0000000000000000'`);
console.log(`style-src is ${kept === true || (Array.isArray(kept) && kept.includes("style-src")) ? "left as written" : "modified"} by the build, by tauri.conf.json`);

/* The reader's own policy for the page (Visuals/frame.tsx INERT_CSP): it allows inline styles. */
const INERT = "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src 'none'\">";
const SIZE = { width: 900, height: 640 };
const ORIGIN = "http://app.test";

async function take(browser, html, policy) {
  const ctx = await browser.newContext({ viewport: SIZE, colorScheme: "light" });
  const page = await ctx.newPage();
  await page.route(`${ORIGIN}/**`, (route) => route.fulfill({
    contentType: "text/html; charset=utf-8", headers: { "Content-Security-Policy": policy }, body: "<!doctype html><html><body></body></html>",
  }));
  await page.goto(`${ORIGIN}/window`);
  const source = /<head[^>]*>/i.test(html) ? html.replace(/<head[^>]*>/i, (head) => head + INERT) : INERT + html;
  await page.evaluate((srcdoc) => new Promise((done) => {
    document.body.style.margin = "0";
    const frame = document.createElement("iframe");
    frame.setAttribute("sandbox", "allow-same-origin allow-scripts");
    frame.style.cssText = "display:block;border:0;width:100vw;height:100vh";
    frame.addEventListener("load", () => done(), { once: true });
    frame.srcdoc = srcdoc;
    document.body.append(frame);
  }), source);
  const state = await page.frames()[1].evaluate(() => {
    const sheets = Array.from(document.querySelectorAll("style"));
    const styled = Array.from(document.querySelectorAll("[style]"));
    return {
      styleElements: sheets.length, applied: sheets.filter((sheet) => sheet.sheet && sheet.sheet.cssRules.length).length,
      styleAttributes: styled.length, appliedAttributes: styled.filter((element) => element.style.length).length,
      font: getComputedStyle(document.body).fontFamily,
    };
  });
  const shot = await page.screenshot();
  await ctx.close();
  return { shot, state };
}

const browser = await engine.launch();
try {
  for (const file of pages) {
    const html = readFileSync(file, "utf8");
    const name = basename(file).replace(/(\.page)?\.html$/, "");
    const cells = [];
    for (const [label, policy] of [["style-src as written in tauri.conf.json", stated], ["style-src with the build's hash and nonce added", modified]]) {
      const { shot, state } = await take(browser, html, policy);
      console.log(`${name}: ${label}: ${JSON.stringify(state)}`);
      cells.push({ label, shot });
    }
    const ctx = await browser.newContext({ viewport: { width: 2 * SIZE.width + 60, height: SIZE.height + 70 } });
    const page = await ctx.newPage();
    await page.setContent(`<body style="margin:20px;background:#777;font:14px system-ui;color:#fff;display:grid;grid-template-columns:1fr 1fr;gap:20px">${
      cells.map((cell) => `<figure style="margin:0"><figcaption style="height:24px">${cell.label}</figcaption><img src="data:image/png;base64,${cell.shot.toString("base64")}" width="${SIZE.width}" height="${SIZE.height}"></figure>`).join("")}</body>`);
    await page.screenshot({ path: resolve(out, `${name}-csp.png`) });
    console.log(`${name}-csp.png`);
    await ctx.close();
  }
} finally {
  await browser.close();
}
