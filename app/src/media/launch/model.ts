import type { Platform, PostKind } from "../types";

/* What the Launches and Results views show. */

/* ---- Launches: an embargoed launch ---- */

/* held: ready, and waiting for the release. scheduled: the release is out, so it has its time. draft: still to read. */
export type LaunchStatus = "held" | "scheduled" | "draft" | "sent" | "previewed";

export interface LaunchSlot {
  platform: Platform;
  /* What goes out here, in a few words ("Two posts, with the 2.15 card"). */
  summary: string;
  length: number;
  limit: number;
  /* The live post, once it has gone out. */
  url?: string;
}

export interface LaunchPreview {
  platform: Platform;
  posts: string[];
  /* The image card the first post carries. */
  card?: { name: string; big: string; lines: string[]; photo?: { url: string; alt: string } };
  link?: string;
}

export interface LaunchPost {
  id: string;
  time: string;
  title: string;
  body: string;
  kind: PostKind;
  parts?: number;
  status: LaunchStatus;
  slots: LaunchSlot[];
  previews: LaunchPreview[];
  /* Where it was drafted from ("From private PR #6672"). */
  from: string;
}

export interface Release {
  repo: string;
  tag: string;
  state: "waiting" | "out";
  /* When the engine last looked and when it looks again, as absolute times (ms since the epoch), so a
     countdown against the clock still counts right across midnight. */
  checkedAt: number | null;
  nextCheckAt: number;
}

export interface LaunchData {
  title: string;
  dateLabel: string;
  pinnedBy: string;
  pinnedOn: string;
  /* The pinned rule: said once, in the person's words. */
  rule: string;
  /* The account each platform's preview is drawn as. */
  handles: Partial<Record<Platform, string>>;
  /* The name over a preview. The engine holds none, so there the account's handle stands for it. */
  brand?: string;
  release: Release;
  posts: LaunchPost[];
}

export type StoredLaunch = LaunchData & { id: string };

/* The person says the release is out: every held post gets its time. Nothing else moves. */
export function releaseLaunch(data: LaunchData): LaunchData {
  return {
    ...data,
    release: { ...data.release, state: "out" },
    posts: data.posts.map((p) => (p.status === "held" ? { ...p, status: "scheduled" } : p)),
  };
}

const MINUTE = 60_000;
const CHECK_EVERY = 10;

/* A time as "10:04", on the local clock. */
export function clockTime(ms: number): string {
  const d = new Date(ms);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

/* Whole minutes until the engine looks again, counted up from `now` (0 once it is due). */
export function untilNextCheck(release: Pick<Release, "nextCheckAt">, now: number): number {
  return Math.max(0, Math.ceil((release.nextCheckAt - now) / MINUTE));
}

export type CheckState = Pick<Release, "checkedAt" | "nextCheckAt">;

/* The engine looked at the release at `at`: when it looked, and when it looks again. */
export function checkedAt(at: number): CheckState {
  return { checkedAt: at, nextCheckAt: at + CHECK_EVERY * MINUTE };
}

/* ---- Results: receipts and the weekly digest ---- */

/* A post's link as the person pasted it, as "host/path" without a scheme: the form the receipts keep. Only an
   http(s) address with a real host counts; anything else (a script, a bare word) is not a link. */
export function normalizePostUrl(input: string): string | null {
  const text = input.trim();
  if (!text || /\s/.test(text)) return null;
  const withScheme = /^[a-z][a-z0-9+.-]*:/i.test(text) ? text : `https://${text}`;
  let url: URL;
  try {
    url = new URL(withScheme);
  } catch {
    return null;
  }
  if ((url.protocol !== "https:" && url.protocol !== "http:") || !url.hostname.includes(".")) return null;
  const path = url.pathname === "/" ? "" : url.pathname;
  return `${url.host}${path}${url.search}`;
}

export type SendState = "sent" | "failed" | "unclear" | "held";

export interface SendStats {
  /* Missing, never 0, where the platform does not report it (Bluesky shows no impressions). */
  views?: number | null;
  likes?: number | null;
  reposts?: number | null;
  replies?: number | null;
  clicks?: number | null;
}

export interface SendStep {
  time: string;
  text: string;
}

export interface Send {
  id: string;
  /* The weekday it went out on ("Fri"). */
  day: string;
  dateLabel?: string;
  time: string;
  platform: Platform;
  account: string;
  title: string;
  /* The line under the title: what the platform said. */
  detail: string;
  state: SendState;
  dryRun?: boolean;
  /* Where it went live, for a sent post. */
  url?: string;
  stats?: SendStats;
  /* The detail pane for a failed or unclear send: its headline and what was seen, in order. */
  headline?: string;
  steps?: SendStep[];
}

/* What the person says is true of a send the platform never answered. */
export type Answer = "page" | "missing" | "unsure";

/* What the person's answer about an unclear send changed: its state, and the link they gave (normalized). */
export interface SendOutcome {
  state: SendState;
  url?: string;
}

/* What the person did with the digest's one change. */
export type ChangeDecision = "taken" | "left";

export interface Cap {
  platform: Platform;
  what: string;
  limit: string;
  left?: string;
  note?: string;
}

export interface ReceiptsData {
  dateLabel: string;
  /* The weekday the day's sends carry in `day` ("Mon"); the others are earlier in the week. */
  today: string;
  sends: Send[];
  caps: Cap[];
  resetAt: string;
}

export interface DigestFigure {
  label: string;
  value: string;
  note: string;
  /* A rise on last week, drawn with an arrow. */
  up?: boolean;
}

export interface PlatformRow {
  platform: Platform;
  account: string;
  posts: number;
  views: number | null;
  likes: number | null;
  reposts: number | null;
  replies: number | null;
  clicks: number | null;
}

export interface Worked {
  day: string;
  platform: Platform;
  title: string;
  detail: string;
  figure: number;
  unit: string;
}

export interface DigestChange {
  title: string;
  why: string;
  shares: { label: string; percent: number }[];
  /* The week, five days of posts as slots; the proposed one is dashed. */
  week: { day: string; slots: number; focus?: boolean }[];
  proposed?: { time: string; platforms: Platform[] };
  note: string;
}

export interface DigestData {
  range: string;
  asOf: string;
  figures: DigestFigure[];
  platforms: PlatformRow[];
  worked: Worked[];
  summary?: string;
  change: DigestChange;
}

export interface ResultsData {
  receipts: ReceiptsData;
  digest: DigestData | null;
}

export interface DigestState {
  read: boolean;
  decision: ChangeDecision | null;
}

export interface StoredResults extends ResultsData {
  receipts: Omit<ReceiptsData, "sends"> & { sends: (Send & { draftId: string; dryRun: boolean })[] };
  digest: (DigestData & DigestState & { week: string }) | null;
}

/* 1400 is "1.4k", 612 stays "612". */
export function shortCount(n: number): string {
  if (n < 1000) return String(n);
  const k = Math.round(n / 100) / 10;
  return `${Number.isInteger(k) ? k : k.toFixed(1)}k`;
}
