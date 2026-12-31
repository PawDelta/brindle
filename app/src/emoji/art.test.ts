// @vitest-environment node
import data from "emojibase-data/en/data.json";
import { expect, it } from "vitest";
import { loadEmojiArt } from "./art";

it("loads all listed characters and skin variants with or without emoji presentation selectors", async () => {
  const variants = data.flatMap((entry) => [entry, ...("skins" in entry ? entry.skins ?? [] : [])]);
  const missing = (await Promise.all(variants.map(async ({ emoji }) => {
    const bare = emoji.replaceAll("\ufe0f", "");
    const [art, withoutSelector, withSelector] = await Promise.all([
      loadEmojiArt(emoji),
      loadEmojiArt(bare),
      loadEmojiArt([...bare].join("\ufe0f") + "\ufe0f"),
    ]);
    return art?.startsWith("<svg ") && art === withoutSelector && art === withSelector ? [] : [emoji];
  }))).flat();
  expect(missing).toEqual([]);
});
