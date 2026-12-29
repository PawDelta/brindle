/* What the Media views show. Fixture data stands in for the daemon until the screens are wired to it
   (fixtures.ts); these are the shapes that wiring will fill. */

import type { LaunchOffer } from "./launch/made";

export type Platform = "x" | "bluesky" | "linkedin" | "instagram" | "facebook" | "youtube" | "tiktok";

export const PLATFORM_NAMES: Record<Platform, string> = {
  x: "X", bluesky: "Bluesky", linkedin: "LinkedIn", instagram: "Instagram", facebook: "Facebook", youtube: "YouTube", tiktok: "TikTok",
};

/* How a post is shaped: the small label under its time. */
export type PostKind = "image" | "text" | "link" | "thread";

export interface PostSlot {
  platform: Platform;
  time: string; // "10:30"
  /* Something needs a look on this platform (the red dot beside its mark). */
  flagged?: boolean;
  /* The live post on this network, once it has gone out. */
  url?: string;
}

export interface TodayPost {
  id: string;
  title: string;
  body: string;
  kind: PostKind;
  /* A thread's length. */
  parts?: number;
  /* Held posts have no time: they wait for the person. */
  held?: boolean;
  slots: PostSlot[];
  /* A short note at the row's end. */
  note?: string;
  /* Reviewed and approved: it goes out at its time. */
  scheduled?: boolean;
  /* It has gone out. */
  sent?: boolean;
  previewed?: boolean;
  /* The live post, where the network gave its address. */
  url?: string;
  /* The picture the post goes out with, if it has one. */
  image?: string;
}

export interface TodayReply {
  id: string;
  /* "by 12:00", "You send". */
  when: string;
  title: string;
  body: string;
  /* How many replies the row stands for ("3 replies drafted"): the section's count adds them up. */
  count: number;
  platforms: Platform[];
}

export interface TodayEvent {
  id: string;
  postId?: string;
  time: string;
  title: string;
  /* Past events show a tick; the stat is what it did ("1.4k views"). */
  done?: boolean;
  previewed?: boolean;
  stat?: string;
  slots: PostSlot[];
  extra?: string;
  /* The live post, once it has gone out. */
  url?: string;
}

export type TodayIssue =
  | { kind: "drafting" }
  | { kind: "account"; accountId: string; platform: Platform; handle: string; disconnected: boolean }
  | { kind: "delivery"; deliveryId: string; platform: Platform; title: string; uncertain: boolean };

export interface TodayData {
  dateLabel: string;
  drafting?: boolean;
  now: string;
  posts: TodayPost[];
  replies: TodayReply[];
  sentToday: number;
  quietUntil: string;
  events: TodayEvent[];
  issues?: TodayIssue[];
  /* Stories with a future date: each an offer to set up a launch, never made without a yes. */
  launchOffers?: LaunchOffer[];
}

export type SourceKind = "site" | "feed" | "github" | "notion" | "mail" | "upload";

export interface SourceRule {
  /* The rule in the person's own words. */
  text: string;
}

export interface WaitingItem {
  id: string;
  text: string;
  ref: string;
}

export interface MediaSource {
  id: string;
  name: string;
  detail: string;
  kind: SourceKind;
  visibility: "public" | "private";
  rule: string;
  waiting?: WaitingItem[];
}

export interface SourcesData {
  sources: MediaSource[];
  suggestions: string[];
  /* What no source's rule can unlock. */
  neverUsed: string[];
}

/* "paused" is Media's own: an account that has stopped sending (media/setup/PauseView). */
export type AccountState = "connected" | "reconnect" | "not-connected" | "unknown" | "invited" | "paused";

export interface MediaAccount {
  id: string;
  /* The Encore server's id for the network account. While Encore is connected the daemon passes the server's own
     account list through, with this on each row. The Mac's local list has none, and then no official list either. */
  serverId?: string | null;
  platform: Platform;
  /* LinkedIn is split in pages and profiles, the others are one group. */
  group: string;
  name: string;
  handle: string;
  followers?: number;
  /* A person's own profile, drawn with their face; the rest are the brand's and wear its logo. */
  person?: boolean;
  /* Which of the faces' colourings a person wears (PersonFace). */
  tone?: number;
  state: AccountState;
  /* The detail pane's rows, in the order shown: label, value, note. */
  settings: { label: string; value: string; note?: string }[];
}
