import { readFileSync } from "node:fs";
import { handColours } from "./emoji-exceptions.mjs";

/** @type {{ EMOJI: [string, string, string][] }} */
const { EMOJI } = await import(new URL("../../design/brindle-emoji/emoji.mjs", import.meta.url).href);
/** @type {{ smileys: Record<string, string> }} */
const { smileys } = await import(new URL("../../design/brindle-emoji/faces.mjs", import.meta.url).href);
/** @type {{ everyday: Record<string, string> }} */
const { everyday } = await import(new URL("../../design/brindle-emoji/everyday.mjs", import.meta.url).href);
/** @type {{ handArt: (base: string, palettes: (string[] | undefined)[]) => string | undefined }} */
const { handArt } = await import(new URL("../../design/brindle-emoji/hands.mjs", import.meta.url).href);

/** @type {{ emoji: string, svg: string }[]} */
const approved = JSON.parse(readFileSync(new URL("../../design/brindle-emoji/original.json", import.meta.url), "utf8"));

/** @param {string} emoji */
export const key = emoji => emoji.replaceAll("\ufe0f", "");
export const tones = /[🏻🏼🏽🏾🏿]/gu;

const drawings = new Map(Object.entries(everyday));
for (const [emoji, art] of Object.entries(smileys)) drawings.set(key(emoji), art);
for (const [emoji, , art] of EMOJI) {
  const normalized = key(emoji);
  // Keep the red heart distinct from the orange heart at chat size.
  drawings.set(normalized, normalized === "❤"
    ? art.replaceAll("#ea7550", "#e04c4e").replaceAll("#cf5636", "#bb323f")
    : art);
}
for (const { emoji, svg } of approved) drawings.set(key(emoji), svg);

/** @param {string} emoji */
export function originalArt(emoji) {
  const normalized = key(emoji);
  const modifiers = normalized.match(tones) ?? [];
  // Mixed-tone handshakes have two directional code points in Unicode.
  const base = normalized.replace(tones, "").replace("🫱\u200d🫲", "🤝");
  return drawings.get(normalized) ?? handArt(base, modifiers.map(tone => handColours[(tone.codePointAt(0) ?? 0) - 0x1f3fb]));
}
