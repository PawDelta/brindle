import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { PLATFORM_NAMES, type Platform } from "../types";
import { countFor } from "./counting";

/* What each network accepts, in the engine's own words (GET /media/networks reads src/brindle/media/networks.py).
   The table below is what the editor starts with and what it falls back to without a daemon; the engine's answer
   replaces it, and a network the engine adds shows up here with no code change: its preview is drawn from these rules. */

export type MediaNeed = "none" | "optional" | "required" | "link_or_image";
export type MediaKind = "image" | "video";

export interface MediaSpec { minAspect?: number; maxAspect?: number; minSeconds?: number; maxSeconds?: number; lengthRequired?: boolean }

export interface NetworkRules {  name: string;
  maxChars: number;
  need: MediaNeed;
  kinds: MediaKind[];
  maxItems: number;
  specs?: Partial<Record<MediaKind, MediaSpec>>;
  titleMax: number;
  titleRequired: boolean;
  /* Whether the engine can hand a thread over to the person to send. */
  takesThread?: boolean;
  /* The shapes the engine can post there (formats.ts draws them). */
  formats?: string[];
  captionLinks?: boolean;
  maxHashtags?: number | null;
}

export type RulesTable = Record<string, NetworkRules>;

const text = (name: string, maxChars: number, formats = ["post"]): NetworkRules => ({ name, maxChars, need: "none", kinds: [], maxItems: 1, titleMax: 0, titleRequired: false, takesThread: true, formats });

export const DEFAULT_RULES: RulesTable = {
  x: { ...text("X", 280, ["post", "thread", "linkcard"]), need: "optional", kinds: ["image", "video"], maxItems: 4 },
  bluesky: { ...text("Bluesky", 300, ["post", "thread"]), need: "optional", kinds: ["image", "video"], maxItems: 4 },
  linkedin: { ...text("LinkedIn", 3000), need: "optional", kinds: ["image", "video"] },
  instagram: {
    name: "Instagram", maxChars: 2200, need: "required", kinds: ["image", "video"], maxItems: 1, titleMax: 0, titleRequired: false, takesThread: false,
    specs: { image: { minAspect: 0.8, maxAspect: 1.91 }, video: { minSeconds: 3, maxSeconds: 900 } }, formats: ["square", "portrait", "reel"],
    captionLinks: false, maxHashtags: 5,
  },
  facebook: { name: "Facebook", maxChars: 63206, need: "link_or_image", kinds: ["image"], maxItems: 1, titleMax: 0, titleRequired: false, takesThread: false, formats: ["feed", "linkshare"] },
  youtube: { name: "YouTube", maxChars: 5000, need: "required", kinds: ["video"], maxItems: 1, titleMax: 100, titleRequired: true, takesThread: false, formats: ["video", "short"], maxHashtags: 60 },
  tiktok: {
    name: "TikTok", maxChars: 2200, need: "required", kinds: ["video"], maxItems: 1, titleMax: 0, titleRequired: false, takesThread: false, formats: ["video"],
    specs: { video: { minSeconds: 3, maxSeconds: 600, lengthRequired: true } }, captionLinks: false,
  },
};

/* The rules the engine sent, over the defaults. */
export function mergeRules(sent: Record<string, Partial<NetworkRules>> | undefined): RulesTable {
  const merged: RulesTable = { ...DEFAULT_RULES };
  for (const [key, rule] of Object.entries(sent ?? {})) {
    const base = merged[key] ?? { ...text(key, 0), name: key };
    merged[key] = { ...base, ...rule, kinds: rule.kinds ?? base.kinds };
  }
  return merged;
}

export function rulesOf(table: RulesTable, platform: string): NetworkRules {
  return table[platform] ?? { ...text(PLATFORM_NAMES[platform as Platform] ?? platform, 0), maxChars: 0 };
}

/* Reads the engine's rules once per client; the defaults stand in until they arrive, and if the daemon has none. */
export function useNetworkRules(client?: DaemonClient | null): RulesTable {
  const [table, setTable] = useState<RulesTable>(DEFAULT_RULES);
  useEffect(() => {
    if (!client) return;
    let live = true;
    client.mediaNetworks().then((r) => { if (live) setTable(mergeRules(r.networks)); }, () => {});
    return () => { live = false; };
  }, [client]);
  return table;
}

export interface Attached {
  kind: MediaKind;
  url: string;
  alt?: string;
  width?: number;
  height?: number;
  seconds?: number;
  /* Where to draw it from, when that is not `url` (a file added here). Never saved. */
  src?: string;
}

/* The media that goes to a network: only those that take it get any. */
export function mediaFor(rules: NetworkRules, media: Attached[]): Attached[] {
  return rules.need === "none" ? [] : media;
}

export function linkFor(rules: NetworkRules, link: string): string {
  return rules.captionLinks === false ? "" : link;
}

const NOUN: Record<string, string> = { "image,video": "a picture or video", image: "a picture", video: "a video" };
const URL_IN_TEXT = /https?:\/\/\S+/i;
const CAPTION_LINK = /(?:https?:\/\/|(?<![\p{L}\p{N}_@])www\.)[^\s<>]+/giu;
const HASHTAG = /(?<![\p{L}\p{M}\p{N}_#])#[\p{L}\p{M}\p{N}_]+/gu;

/* Plain-word reasons a post would be refused on a network: the engine's media_problems, with its own wording, plus the
   length. Empty when the post is fine. */
export function problemsFor(platform: Platform, rules: NetworkRules, post: { text: string; link: string; media: Attached[]; title: string; thread?: string[]; fitted?: boolean }): string[] {
  const out: string[] = [];
  const name = rules.name;
  const body = post.text.trim();
  if (!body) out.push(`${name} has nothing to post yet.`);
  const over = countFor(platform, post.text, post.link) - rules.maxChars;
  // words Media drafted and nobody has changed are already fitted: their length is never the person's to fix
  if (!post.fitted && rules.maxChars && over > 0) out.push(`${name} is ${over.toLocaleString("en-US")} character${over === 1 ? "" : "s"} too long.`);
  const copy = `${post.text}\n${post.link}`;
  if (rules.captionLinks === false && copy.match(CAPTION_LINK)) out.push(`${name} captions cannot include links.`);
  if (rules.maxHashtags != null) {
    const withoutLinks = `${post.title}\n${copy}`.replace(CAPTION_LINK, " ");
    if ((withoutLinks.match(HASHTAG)?.length ?? 0) > rules.maxHashtags) {
      out.push(`${name} takes up to ${rules.maxHashtags} hashtags.`);
    }
  }
  const thread = post.thread ?? [];
  if (thread.length > 0 && rules.takesThread === false) out.push(`${name} cannot take a thread yet.`);
  thread.forEach((part, i) => {
    const long = countFor(platform, part) - rules.maxChars;
    if (!part.trim()) out.push(`Post ${i + 2} of the thread has nothing in it yet.`);
    else if (rules.maxChars && long > 0) out.push(`Post ${i + 2} of the thread is ${long.toLocaleString("en-US")} character${long === 1 ? "" : "s"} too long for ${name}.`);
  });
  const media = mediaFor(rules, post.media);
  if (rules.need !== "none") {
    if (media.length === 0) {
      const noun = NOUN[[...rules.kinds].sort().join(",")] ?? "media";
      if (rules.need === "required") out.push(`${name} needs ${noun} with every post.`);
      else if (rules.need === "link_or_image" && !URL_IN_TEXT.test(`${post.text}\n\n${post.link}`)) out.push(`${name} posts need a link or a picture.`);
    }
    if (media.length > rules.maxItems) out.push(`${name} takes ${rules.maxItems} per post.`);
    else if (media.length > 1 && media.some((item) => item.kind === "video")) out.push(`${name} takes one video on its own.`);
    for (const item of media) {
      if (!rules.kinds.includes(item.kind)) { out.push(`${name} does not take ${item.kind}s here.`); continue; }
      const spec = rules.specs?.[item.kind];
      if (!spec) continue;
      if (spec.lengthRequired && !item.seconds) out.push(`${name} needs to know how long the ${item.kind} is.`);
      if (item.width && item.height) {
        const ratio = item.width / item.height;
        if ((spec.minAspect && ratio < spec.minAspect) || (spec.maxAspect && ratio > spec.maxAspect)) out.push(`The ${item.kind} shape is outside what ${name} accepts.`);
      }
      if (item.seconds && ((spec.minSeconds && item.seconds < spec.minSeconds) || (spec.maxSeconds && item.seconds > spec.maxSeconds))) {
        out.push(`The ${item.kind} length is outside what ${name} accepts.`);
      }
    }
  }
  if (rules.titleMax) {
    const title = post.title.trim();
    if (!title && rules.titleRequired) out.push(`${name} needs a title.`);
    else if (title.length > rules.titleMax) out.push(`The ${name} title is over ${rules.titleMax} characters.`);
  }
  return out;
}
