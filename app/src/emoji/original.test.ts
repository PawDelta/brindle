// @vitest-environment node
import { createRequire } from "node:module";
import data from "emojibase-data/en/data.json";
import { expect, it } from "vitest";
import { originalArt } from "../../scripts/emoji-original.mjs";
import { emojiKey, loadEmojiArt } from "./art";

const require = createRequire(import.meta.url);
const excluded = new Set(["🤐", "😬", "🥴", "👺"]);
const paths = (art: string) => [...art.matchAll(/\s+d=(?:"([^"]+)"|'([^']+)')/g)]
  .map(([, double, single]) => double ?? single);

it("serves original art for smileys and all hand variants", async () => {
  const required = data.filter(entry =>
    (entry.group === 0 && !excluded.has(entry.emoji)) ||
    (entry.group === 1 && entry.subgroup !== undefined && entry.subgroup >= 16 && entry.subgroup <= 21),
  ).flatMap(entry => [entry, ...("skins" in entry ? entry.skins ?? [] : [])]);

  const failures = (await Promise.all(required.map(async ({ emoji }) => {
    const drawing = originalArt(emoji);
    return drawing && await loadEmojiArt(emoji) ===
      `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48">${drawing}</svg>` ? [] : [emoji];
  }))).flat();
  expect(failures).toEqual([]);
});

it("serves licensed Fluent art for the goblin", async () => {
  const { icons } = require("@iconify-json/fluent-emoji-flat/icons.json") as { icons: Record<string, { body: string }> };
  expect(originalArt("👺")).toBeUndefined();
  expect(paths(await loadEmojiArt("👺") ?? "")).toEqual(paths(icons.goblin.body));
});

it("uses no installed source paths in served original art", async () => {
  const installed = new Set<string>();
  for (const source of ["fluent-emoji-flat", "noto", "flag"]) {
    const { icons } = require(`@iconify-json/${source}/icons.json`) as { icons: Record<string, { body: string }> };
    for (const icon of Object.values(icons)) {
      for (const d of paths(icon.body)) installed.add(d);
    }
  }
  const matching = new Set<string>();
  for (const entry of data) {
    for (const { emoji } of [entry, ...("skins" in entry ? entry.skins ?? [] : [])]) {
      if (!originalArt(emoji)) continue;
      const art = await loadEmojiArt(emoji);
      for (const d of paths(art ?? "")) if (installed.has(d)) matching.add(emojiKey(emoji));
    }
  }
  expect([...matching]).toEqual([]);
});
