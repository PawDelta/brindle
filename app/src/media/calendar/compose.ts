import type { Attached } from "../composer/rules";
import type { Platform } from "../types";
import { addDays } from "./dates";
import type { AccountSlot, CalendarDraftInput, CalPost, CalSlot, Wants } from "./types";

/* What a post is made of while it is written. The limits and the counting are the editor's own
   (../composer/counting), the one counter every Media view uses; it weighs the text built here (outgoingText). */

export function splitOpening(text: string): [string, string] {
  const t = text.trim();
  const m = /^(.*?[.!?])(?:\s+|$)/s.exec(t);
  if (!m) return [t, ""];
  return [m[1], t.slice(m[0].length)];
}

/* The text the previews show: the notes, their first sentence swapped for the opening line picked or written, if any. */
export function previewText(text: string, openings: string[] | undefined, opening: number | undefined, custom?: string): string {
  const picked = custom?.trim() || (opening === undefined ? undefined : openings?.[opening]);
  if (!picked) return text.trim();
  return `${picked} ${splitOpening(text)[1]}`.trim();
}

/* Which ends the engine strips: Python's str.strip, not JS's trim (which also strips U+FEFF and leaves U+0085 and
   U+001C to U+001F). The backslashes are doubled so the pattern sees the escapes. */
const SPACE = "\\t-\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
const ENDS = new RegExp(`^[${SPACE}]+|[${SPACE}]+$`, "g");
export const engineTrim = (text: string): string => text.replace(ENDS, "");

/* A link as typed or pasted, without the whitespace and byte order marks at its ends. The engine reads a link's scheme
   from its first character, so a mark before it would make it unreadable; the engine keeps one it is sent. */
const LINK_ENDS = new RegExp(`^[${SPACE}\\ufeff]+|[${SPACE}\\ufeff]+$`, "g");
export const cleanLink = (link: string): string => link.replace(LINK_ENDS, "");

/* The link as it is saved and sent: cleaned, with a scheme, which the engine requires and the calendar adds when it
   saves. Preview, eligibility and save all take the link this way. */
export function normalizeLink(link: string): string {
  const entered = cleanLink(link);
  return entered && !entered.includes("://") ? `https://${entered}` : entered;
}

/* The text a post goes out as, the way the engine builds it when it schedules: the text, stripped as the engine strips
   it, with the saved link after a blank line, on every platform. The counter and the engine's limit check weigh this
   one text. */
export function outgoingText(body: string, link: string): string {
  const url = normalizeLink(link);
  return url ? `${engineTrim(body)}\n\n${url}` : engineTrim(body);
}

/* Where a new post goes by default: tomorrow, on all three platforms. */
export const DEFAULT_SLOTS: (CalSlot & { platform: Platform })[] = [{ platform: "x", time: "10:30" }, { platform: "bluesky", time: "11:00" }, { platform: "linkedin", time: "12:00" }];

export interface PostInput {
  text: string;
  link: string;
  opening?: number;
  customOpening?: string;
  edits?: Partial<Record<Platform, string>>;
  media?: Attached[];
  postTitle?: string;
  thread?: string[];
  wants?: Wants;
  sourceItemIds?: string[];
  sourceRules?: CalPost["sourceRules"];
  unposted?: boolean;
  /* Where and when, as the editor's Change set them; absent, the post keeps its own or takes tomorrow's defaults. */
  date?: string;
  slots?: AccountSlot[];
  email?: CalendarDraftInput["email"];
  /* The first post, in slot order, that has text, as it will go out: what names a post written without notes. */
  fallback?: string;
}

/* The post a draft or a scheduling makes: a new one, or the one being edited with its text changed. */
export function composePost(existing: CalPost | undefined, input: PostInput, status: "draft" | "scheduled", today: string, id: string): CalPost {
  // with no notes, the post is named from what its first platform with a post will say
  const [first, rest] = splitOpening(input.text.trim() ? input.text : input.fallback?.trim() ?? "");
  const title = first.length > 60 ? `${first.slice(0, 57).trimEnd()}…` : first;
  const link = cleanLink(input.link) || undefined;
  return {
    kind: link ? "link" : "text",
    slots: DEFAULT_SLOTS,
    date: addDays(today, 1),
    ...existing,
    id: existing?.id ?? id,
    status,
    title,
    summary: rest || first,
    text: input.text,
    link,
    opening: input.opening,
    customOpening: input.customOpening?.trim() || undefined,
    edits: input.edits && Object.keys(input.edits).length > 0 ? input.edits : undefined,
  };
}
