import { engineTrim, outgoingText } from "../calendar/compose";
import { countText, prefixWithin } from "../emoji/count";
import type { Platform } from "../types";

/* The one character counter every Media editor uses: the composer, the morning review, Drafts and the previews.
   It weighs the text that goes out, the way the engine does when it schedules (drafts._length): stripped as the
   engine strips it, with a link after a blank line. How each network counts that text (X's weights and links,
   Bluesky's graphemes, YouTube's bytes, UTF-16 units elsewhere) is ../emoji/count, which the engine keeps to. */

export const LIMITS: Record<Platform, number> = {
  x: 280, bluesky: 300, linkedin: 3000, instagram: 2200, facebook: 63206, youtube: 5000, tiktok: 2200,
};

/* What the link adds on its own: its gap and its weight. */
const linkCost = (platform: Platform, link: string): number => outgoingText("", link) ? countText(platform, outgoingText("", link)) : 0;

export function countFor(platform: Platform, text: string, link = ""): number {
  return countText(platform, outgoingText(text, link));
}

export function overBy(platform: Platform, text: string, link = "", limit: number = LIMITS[platform]): number {
  return Math.max(0, countFor(platform, text, link) - limit);
}

/* Where in `text` the count first goes over the limit (a string index, never inside an emoji or a link), or -1 while
   it fits. */
export function overflowFrom(platform: Platform, text: string, link = "", limit: number = LIMITS[platform]): number {
  if (countFor(platform, text, link) <= limit) return -1;
  const body = engineTrim(text);
  const offset = body ? text.indexOf(body) : 0;
  const kept = prefixWithin(platform, body, limit - linkCost(platform, link));
  return kept.length >= body.length ? -1 : offset + kept.length;
}
