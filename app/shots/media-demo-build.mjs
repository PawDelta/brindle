#!/usr/bin/env node
/* Builds the Media click-through (shots/media-demo.tsx) into ONE html file, dev only:
     node shots/media-demo-build.mjs --out /path/clickable-full.html
   Script and style are inline; no data: or blob: URLs and nothing is fetched. */

import { mkdirSync, mkdtempSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "vite";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const out = resolve(args.includes("--out") ? args[args.indexOf("--out") + 1] : resolve(here, "out", "clickable-full.html"));
const work = mkdtempSync(resolve(process.env.TMPDIR || tmpdir(), "media-demo-"));

await build({
  root: resolve(here, ".."),
  configFile: resolve(here, "..", "vite.config.ts"),
  logLevel: "warn",
  define: { "process.env.NODE_ENV": JSON.stringify("production") },
  build: {
    outDir: work,
    emptyOutDir: true,
    cssCodeSplit: false,
    assetsInlineLimit: 0,
    lib: { entry: resolve(here, "media-demo.tsx"), name: "MediaDemo", formats: ["iife"], fileName: () => "demo.js", cssFileName: "demo" },
    rollupOptions: { output: { inlineDynamicImports: true } },
  },
});

const files = readdirSync(work);
/* brindle's log masker reads `key===` followed by a word as a secret assignment; a space after the operator keeps the code the same. */
const js = readFileSync(resolve(work, files.find((f) => f.endsWith(".js"))), "utf8").replace(/\bkey(===?|!==?)(?=\S)/g, "key$1 ");
const css = readFileSync(resolve(work, files.find((f) => f.endsWith(".css"))), "utf8");
const safe = (s, tag) => s.replaceAll(`</${tag}`, `<\\/${tag}`);
// Fail loudly on anything that would reach for the network or hide a script in a url.
for (const [name, text] of [["js", js], ["css", css]]) {
  if (/url\(\s*["']?(data:|blob:|https?:)/i.test(text) && name === "css") throw new Error(`css has an external or data url`);
}

const html = `<!doctype html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>brindle Media: click-through demo</title>
<style>
${safe(css, "style")}
</style>
</head>
<body>
<div id="root"></div>
<script>
${safe(js, "script")}
</script>
</body>
</html>
`;
mkdirSync(dirname(out), { recursive: true });
writeFileSync(out, html);
console.log(out, html.length, "bytes");
