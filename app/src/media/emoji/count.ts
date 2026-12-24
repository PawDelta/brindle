import twitterText from "twitter-text";
import type { Platform } from "../types";

// the package's ES build offers its functions as one default object
const { extractUrlsWithIndices, parseTweet } = twitterText;

/* How each platform counts a post, and where a post can be cut. One place, so the counter, the over-the-limit
   highlight, Shorten and the engine's own check (src/brindle/media/emoji.py, which keeps to the same cases in
   tests/media/emoji_cases.json) agree.

   - X weighs the text as twitter-text's parseTweet does: a link is 23 however long it is, an emoji sequence (a ZWJ
     family, a flag, a skin tone, a keycap) is 2, other characters 1 or 2 by range.
   - Bluesky counts graphemes (what a person sees as one character) against 300.
   - YouTube counts UTF-8 bytes; every other platform counts UTF-16 code units, which is what String.length is.

   The count is of the text that goes out: where a link travels with a post it is in the text handed here. */

const segmenter = new Intl.Segmenter(undefined, { granularity: "grapheme" });
const utf8 = new TextEncoder();

/* What a person sees as one character: an emoji and its ZWJ joins, skin tone or flag stay in one piece. */
export function graphemes(text: string): string[] {
  return Array.from(segmenter.segment(text), (s) => s.segment);
}

const bytes = (text: string) => utf8.encode(text).length;

/* The parts a cut can fall between: graphemes, and on X each link whole. */
function pieces(platform: Platform, text: string): string[] {
  const clusters = graphemes(text);
  if (platform !== "x") return clusters;
  const links = new Map(extractUrlsWithIndices(text).map((u) => [u.indices[0], u.url.length]));
  const out: string[] = [];
  let at = 0;
  let held = 0;
  for (const cluster of clusters) {
    if (held === 0 && links.has(at)) {
      out.push("");
      held = links.get(at)!;
    }
    if (held > 0) {
      out[out.length - 1] += cluster;
      held -= cluster.length;
    } else out.push(cluster);
    at += cluster.length;
  }
  return out;
}

/* What one piece of a post costs on a platform. */
function unit(platform: Platform, piece: string): number {
  if (platform === "x") return parseTweet(piece).weightedLength;
  if (platform === "bluesky") return 1;
  if (platform === "youtube") return bytes(piece);
  return piece.length;
}

export function countText(platform: Platform, text: string): number {
  if (platform === "x") return parseTweet(text).weightedLength;
  if (platform === "bluesky") return graphemes(text).length;
  if (platform === "youtube") return bytes(text);
  return text.length;
}

/* The string indexes a cut can fall at, from the start to the end of `text`: between graphemes, never inside an X link. */
export function cutPoints(platform: Platform, text: string): number[] {
  const at = [0];
  for (const piece of pieces(platform, text)) at.push(at[at.length - 1] + piece.length);
  return at;
}

/* The longest start of `text` that counts at most `room`, cut between graphemes: never inside an emoji, a ZWJ
   sequence or an X link. */
export function prefixWithin(platform: Platform, text: string, room: number): string {
  let used = 0;
  const kept: string[] = [];
  for (const piece of pieces(platform, text)) {
    used += unit(platform, piece);
    if (used > room) break;
    kept.push(piece);
  }
  // a piece beside its neighbours can weigh differently than alone (a link needs what comes before it)
  while (kept.length > 0 && countText(platform, kept.join("")) > room) kept.pop();
  return kept.join("");
}

/* The words that fit the limit, and the rest. */
export function splitAtLimit(platform: Platform, text: string, limit: number): [string, string] {
  const kept = prefixWithin(platform, text, limit);
  return [kept, text.slice(kept.length)];
}

/* `text` with `emoji` put over the selection: the new text and where the caret goes. */
export function insertAt(text: string, emoji: string, start: number, end: number): { text: string; caret: number } {
  const from = Math.max(0, Math.min(start, text.length));
  const to = Math.max(from, Math.min(end, text.length));
  return { text: text.slice(0, from) + emoji + text.slice(to), caret: from + emoji.length };
}
