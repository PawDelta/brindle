import { normalizeLink, outgoingText } from "../calendar/compose";
import type { SendOutcome, SourceDraft, Wants } from "../calendar/types";
import { PLATFORM_NAMES, type Platform } from "../types";
import { countFor } from "./counting";
import { linkFor, mediaFor, problemsFor, rulesOf, type Attached, type RulesTable } from "./rules";

/* What the editor holds while a post is written: one shared text, the words changed for a single network, the
   picture or video, a title where a network wants one, and where and when it goes. */

/* One network the post goes to: the account it posts from, and when. `on` is whether it is going there at all. */
export interface Target {
  platform: Platform;
  on: boolean;
  accountId?: string;
  handle?: string;
  name?: string;
  followers?: number;
  /* "2026-12-16" and "09:00", in the person's own time. */
  date: string;
  time: string;
  /* On a post that has gone out: what became of this network's send. */
  state?: SendOutcome;
}

export interface PostDoc {
  text: string;
  link: string;
  /* A network's own words, in place of the shared text. */
  edits: Partial<Record<Platform, string>>;
  media: Attached[];
  title: string;
  /* The posts after the first, when the post is a thread. */
  thread: string[];
  wants?: Wants;
  /* The source items Media drafted the words from; a duplicate carries them too. */
  sourceItemIds?: string[];
  sourceRules?: SourceDraft["sourceRules"];
  targets: Target[];
  /* The picture, video, title and link a single network was drafted with, where they differ from network to network
     (the morning review). A network not listed uses `media`, `title` and `link`. */
  own?: Partial<Record<Platform, { media: Attached[]; title: string; link?: string }>>;
}

export const linkOf = (doc: PostDoc, platform: Platform): string => doc.own?.[platform]?.link ?? doc.link;

/* The engine writes a story's link as the last paragraph of a post. Taken apart here so the preview draws it as the
   link it is, and put back together when the words are kept. */
export function splitLink(text: string): { body: string; link: string } {
  const found = /^([\s\S]*\S)\n\n((?:https?:\/\/|(?:[\w-]+\.)+[a-z]{2,}\/)\S*)\s*$/i.exec(text);
  return found ? { body: found[1], link: found[2] } : { body: text, link: "" };
}
export const joinLink = (body: string, link: string): string => (normalizeLink(link) ? outgoingText(body, link) : body);

export const mediaOf = (doc: PostDoc, platform: Platform): Attached[] => doc.own?.[platform]?.media ?? doc.media;
export const titleOf = (doc: PostDoc, platform: Platform): string => doc.own?.[platform]?.title ?? doc.title;

/* Changes the picture, video or title a network posts with: that network's own where it has one, else the post's. */
export function withAssets(doc: PostDoc, platform: Platform, change: (assets: { media: Attached[]; title: string }) => { media: Attached[]; title: string }): PostDoc {
  const own = doc.own?.[platform];
  if (own) return { ...doc, own: { ...doc.own, [platform]: change(own) } };
  return { ...doc, ...change({ media: doc.media, title: doc.title }) };
}

/* The account a network can post from, for Change. */
export interface AccountOption {
  id: string;
  platform: Platform;
  handle: string;
  name?: string;
  followers?: number;
}

export const textFor = (doc: PostDoc, platform: Platform): string => doc.edits[platform] ?? doc.text;
export const activeTargets = (doc: PostDoc): Target[] => doc.targets.filter((t) => t.on);

/* Nothing written yet, so nothing to keep. */
export const isEmptyDoc = (doc: PostDoc): boolean =>
  doc.text.trim() === "" && doc.media.length === 0 && Object.values(doc.edits).every((t) => !t?.trim());

export const sameDoc =(a: PostDoc, b: PostDoc): boolean => JSON.stringify(a) === JSON.stringify(b);

export interface NetworkCheck {
  platform: Platform;
  name: string;
  problems: string[];
  /* Characters over the limit, when length is the problem. */
  over: number;
}

/* The words and link Media drafted for a network, where the person has not saved their own. */
export type Drafted = Partial<Record<Platform, { text: string; link: string }>>;

/* Still exactly what Media drafted, so fitted to the network already. */
export const isDrafted = (doc: PostDoc, platform: Platform, drafted?: Drafted): boolean => {
  const was = drafted?.[platform];
  return !!was && textFor(doc, platform) === was.text && linkOf(doc, platform) === was.link;
};

export function checkNetworks(doc: PostDoc, table: RulesTable, drafted?: Drafted): NetworkCheck[] {
  const targets = activeTargets(doc);
  // an unwritten reply is never saved, so it holds nothing back once no network on the post takes a thread
  const thread = targets.some((t) => rulesOf(table, t.platform).takesThread !== false) ? doc.thread : doc.thread.filter((part) => part.trim());
  return targets.map((t) => {
    const rules = rulesOf(table, t.platform);
    const text = textFor(doc, t.platform);
    const link = linkFor(rules, linkOf(doc, t.platform));
    const fitted = isDrafted(doc, t.platform, drafted);
    const over = rules.maxChars && !fitted ? Math.max(0, countFor(t.platform, text, link) - rules.maxChars) : 0;
    return { platform: t.platform, name: rules.name || PLATFORM_NAMES[t.platform], over, problems: problemsFor(t.platform, rules, { text, link, media: mediaOf(doc, t.platform), title: titleOf(doc, t.platform), thread, fitted }) };
  });
}

const list = (names: string[]) => names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;

/* The one plain line under the post: that it is fine, or what is not. */
export function statusLine(
  doc: PostDoc, table: RulesTable, shortenable: (platform: Platform) => boolean = () => true, drafted?: Drafted,
  includesEmail = false,
): { ok: boolean; headline: string; detail: string; fix?: Platform } {
  const checks = checkNetworks(doc, table, drafted);
  if (checks.length === 0) return { ok: false, headline: "Choose where this post goes.", detail: "" };
  const bad = checks.filter((c) => c.problems.length > 0);
  if (bad.length > 0) {
    const first = bad[0];
    const good = checks.filter((c) => c.problems.length === 0).map((c) => c.name);
    return {
      ok: false,
      headline: first.problems[0],
      detail: good.length > 0 ? `${list(good)} ${good.length === 1 ? "looks" : "look"} fine.` : "",
      // Shorten is offered for the first network that is too long and has a cut that fits
      fix: bad.find((c) => c.over > 0 && shortenable(c.platform))?.platform,
    };
  }
  const names = list(checks.map((c) => c.name));
  const carrying = checks.filter((c) => mediaOf(doc, c.platform).length > 0);
  const textOnly = carrying.filter((c) => mediaFor(rulesOf(table, c.platform), mediaOf(doc, c.platform)).length === 0).map((c) => c.name);
  const parts: string[] = [];
  const attached = carrying.every((c) => mediaOf(doc, c.platform).every((m) => m.kind === "video")) ? "video" : "picture";
  if (carrying.length > 0 && textOnly.length < carrying.length) parts.push(`The ${attached}`);
  const withLink = checks.filter((c) => linkFor(rulesOf(table, c.platform), linkOf(doc, c.platform)).trim());
  if (withLink.length === checks.length) parts.push(parts.length ? "link" : "The link");
  const included = parts.length ? `${parts.join(" and ")} ${parts.length > 1 ? "are" : "is"} included.` : "";
  const skipped = textOnly.length > 0 ? ` The ${attached} isn't posted to ${list(textOnly)} yet.` : "";
  const linkNote = doc.link.trim() && withLink.length < checks.length
    ? withLink.length ? `The shared link goes to ${list(withLink.map((c) => c.name))}.` : "The shared link is left off."
    : "";
  const destinations = includesEmail ? `${names}, and in the email` : names;
  return { ok: true, headline: `Looks right on ${destinations}.`, detail: [included, skipped.trim(), linkNote].filter(Boolean).join(" ") };
}

/* Local date and time to an RFC 3339 stamp with its offset, as the engine's queue wants it. */
export function dueAt(date: string, time: string): string {
  return new Date(`${date}T${time}`).toISOString();
}

/* The engine's stamp back to the person's local date and time. */
export function localParts(stamp: string): { date: string; time: string } {
  const d = new Date(stamp);
  const pad = (n: number) => String(n).padStart(2, "0");
  return { date: `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`, time: `${pad(d.getHours())}:${pad(d.getMinutes())}` };
}
