import { cutPoints } from "../emoji/count";
import type { Platform } from "../types";
import { countFor } from "./counting";

/* Shorten: the text cut back to a sentence, clause or word that fits, with a trailing command line kept while it
   leaves room. Null where nothing is over. `link` is what the network counts beside the text. */

/* The least prose worth keeping beside a trailing command. */
const MIN_PROSE = 40;

export function shortenText(platform: Platform, text: string, limit: number, link = ""): { text: string; cut: string } | null {
  const fits = (t: string) => countFor(platform, t, link) <= limit;
  if (fits(text)) return null;
  const split = text.lastIndexOf("\n\n");
  const code = split >= 0 && /^brew /.test(text.slice(split + 2)) ? text.slice(split) : "";
  const room = (tail: string) => {
    // the longest prefix of the body that fits beside the tail and the full stop a cut may add, ending between
    // graphemes: a cut never falls inside an emoji, a ZWJ sequence or an X link
    const points = cutPoints(platform, text.slice(0, text.length - tail.length));
    let lo = 0;
    let hi = points.length - 1;
    while (lo < hi) {
      const mid = Math.ceil((lo + hi) / 2);
      if (fits(text.slice(0, points[mid]) + "." + tail)) lo = mid; else hi = mid - 1;
    }
    return points[lo];
  };
  // a command that leaves the prose too little room is shortened with the rest
  let tail = code;
  let at = room(tail);
  if (tail && at < MIN_PROSE) { tail = ""; at = room(tail); }
  // nothing of the words fits beside the link and a full stop: there is no cut to offer, and the words stay as written
  if (at === 0) return null;
  const body = text.slice(0, text.length - tail.length);
  const head = body.slice(0, at);
  const sentence = Math.max(head.lastIndexOf(". "), head.lastIndexOf("? "), head.lastIndexOf("! "));
  let end: number;
  let stop = "";
  if (sentence > at * 0.4) end = sentence + 1;
  else {
    const clause = head.lastIndexOf(", ");
    const space = clause > at * 0.4 ? clause : head.lastIndexOf(" ");
    end = space > 0 ? space : head.length;
    stop = ".";
  }
  const kept = body.slice(0, end).replace(/[,;:\s]+$/, "");
  const shortened = kept + stop + tail;
  if (!kept.trim() || !fits(shortened)) return null;
  return { text: shortened, cut: body.slice(end).replace(/^[,\s]+/, "").replace(/\.$/, "") };
}
