import type { Attached } from "../composer/rules";
import type { EmailDraft } from "../email/types";
import type { Platform, PostKind } from "../types";

/* What the Calendar, Drafts and Write-a-post views hold. */

/* sent: has gone out. scheduled: will go out at its times. draft: saved, not scheduled. held: waits for the person. */
export type PostStatus = "sent" | "scheduled" | "draft" | "held";

export interface SourceDraft {
  text: string;
  sourceItemIds: string[];
  sourceRules: Record<string, string | null>;
}

export interface CalSlot {
  /* "email" is an email going out through the person's own email tool. */
  platform: Platform | "email";
  time: string; // "10:30"
  date?: string;
  /* Something needs a look on this platform (the red dot beside its mark). */
  flagged?: boolean;
  /* The live post, once it has gone out and the network gave its address. */
  url?: string;
  /* What became of the send, once it was tried. unsure: the network never answered. */
  state?: SendOutcome;
  /* The account it went from, kept when that account is gone. */
  handle?: string;
}

export type SendOutcome = "sent" | "previewed" | "failed" | "unsure";

/* A fact the post states, and where brindle found it; a claim left out is shown struck. */
export interface CalClaim {
  text: string;
  source: string;
  left?: boolean;
}

export interface CalPost {
  id: string;
  launchId?: string;
  email?: EmailDraft;
  /* "2026-12-15" */
  date: string;
  plannedDate?: string;
  revision?: number;
  accountSlots?: AccountSlot[];
  locked?: boolean;
  title: string;
  /* The shorter title a month cell has room for. */
  short?: string;
  /* The line under the title in the feed. */
  summary: string;
  kind: PostKind | "email";
  /* A thread's length. */
  parts?: number;
  status: PostStatus;
  slots: CalSlot[];
  /* What a sent post did ("2.3k views"). */
  stat?: string;
  /* A short note at the row's end. */
  note?: string;
  /* A Media draft whose words the person saved themselves. */
  own?: boolean;
  /* The person's own notes: what the previews are made from. */
  text: string;
  link?: string;
  /* Other ways the post could open; the chosen one stands in for the notes' first sentence. */
  openings?: string[];
  /* Which of them the person picked. */
  opening?: number;
  /* An opening line the person wrote themselves, in place of the ones offered. */
  customOpening?: string;
  /* A platform's post the person rewrote in its preview; it stands in for the text made from the notes. */
  edits?: Partial<Record<Platform, string>>;
  /* The picture or video the person attached, and the title a network such as YouTube wants. */
  media?: Attached[];
  postTitle?: string;
  /* The posts after the first, when it is a thread. */
  thread?: string[];
  wants?: Wants;
  sourceItemIds?: string[];
  sourceRules?: SourceDraft["sourceRules"];
  claims?: CalClaim[];
}

/* The shape a draft was started in: the editor opens with room for what it still lacks. */
export type Wants = "image" | "video" | "link" | "thread";

export interface CalendarData {
  /* "2026-12-14" */
  today: string;
  now: string;
  /* A stretch with nothing going out. */
  quiet: { from: string; to: string; until: string } | null;
  posts: CalPost[];
  accounts?: CalendarAccount[];
}

export interface CalendarAccount {
  id: string;
  platform: Platform;
  handle: string;
  name?: string;
  followers?: number;
}

export interface AccountSlot {
  accountId: string;
  dueAt?: string;
}

export interface CalendarDraftInput {
  text: string;
  date: string;
  link?: string;
  opening?: number;
  customOpening?: string;
  openings?: string[];
  edits?: Partial<Record<Platform, string>>;
  media?: Attached[];
  postTitle?: string;
  thread?: string[];
  wants?: Wants;
  /* The source items the words were drafted from. The engine keeps them and holds the post to their rules. */
  sourceItemIds?: string[];
  sourceRules?: SourceDraft["sourceRules"];
  /* A new post for source items that wait in Drafts: refused if another window has used one of them since. */
  unposted?: boolean;
  status: "draft" | "scheduled";
  slots: AccountSlot[];
  email?: Pick<EmailDraft, "id" | "revision">;
}
