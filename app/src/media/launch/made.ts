import type { MarkKind } from "../parts";

/* Launches the person makes, as the engine holds them (brindle.media.made_launches). */

export type HoldMode = "page" | "time" | "none";
export type EndChoice = "drafts" | "discard";
export type MadePostStatus = "draft" | "waiting" | "approved" | "scheduled" | "sent" | "previewed";
export type Phase = "before" | "day" | "after";

export interface MadePost {
  id: string;
  revision: number;
  phase: Phase;
  at: string;
  title: string;
  text: string;
  platforms: MarkKind[];
  status: MadePostStatus;
  locked: boolean;
  /* Lines a date move made wrong: the post waits to be checked again. */
  flags: string[];
}

export interface MadeEmail {
  id: string;
  postId: string;
  subject: string;
  at: string | null;
  status: "draft" | "scheduled" | "sent";
}

export interface MadeLaunch {
  id: string;
  revision: number;
  name: string;
  launchAt: string;
  dateLabel: string;
  about: string;
  pageUrl: string | null;
  hold: HoldMode;
  holdUntil: string | null;
  pageLive: boolean;
  networks: MarkKind[];
  state: "running" | "ended";
  endedAt: string | null;
  origin: "made" | "offer" | "sentence";
  holding: boolean;
  nextCheckAt: string | null;
  posts: MadePost[];
  emails: MadeEmail[];
}

/* What the New launch and Edit forms send. */
export interface LaunchFields {
  name: string;
  launchAt: string;
  about: string;
  pageUrl: string;
  hold: HoldMode;
  holdUntil: string | null;
  networks: MarkKind[];
}

export interface MovePreview {
  from: string;
  to: string;
  dateLabel: string;
  days: number;
  posts: number;
  emails: number;
  flagged: { postId: string; line: string }[];
}

export interface ReadBack {
  name: string;
  launchAt: string;
  dateLabel: string;
  about: string;
  pageUrl: string | null;
  hold: HoldMode;
  holdUntil: string | null;
  networks: MarkKind[];
}

export type TellReply =
  | { kind: "new"; sentence: string; launch: ReadBack }
  | { kind: "change"; sentence: string; launchId: string; name: string; changes: Partial<LaunchFields>; launch: ReadBack; preview?: MovePreview };

export interface LaunchOffer {
  id: string;
  name: string;
  launchAt: string;
  dateLabel: string;
  about: string;
  pageUrl: string;
}

export const ALL_NETWORKS: MarkKind[] = ["x", "bluesky", "linkedin", "email"];

/* "2026-12-17T09:00" in the person's own time, for a datetime-local field, and back. */
export function localInput(iso: string): string {
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function fromInput(value: string): string {
  const d = new Date(value);
  const offset = -d.getTimezoneOffset();
  const pad = (n: number) => String(Math.floor(Math.abs(n))).padStart(2, "0");
  const sign = offset >= 0 ? "+" : "-";
  return `${value.length === 16 ? `${value}:00` : value}${sign}${pad(offset / 60)}:${pad(offset % 60)}`;
}

export function fieldsOf(launch: MadeLaunch | ReadBack): LaunchFields {
  return {
    name: launch.name, launchAt: launch.launchAt, about: launch.about, pageUrl: launch.pageUrl ?? "",
    hold: launch.hold, holdUntil: launch.holdUntil, networks: launch.networks,
  };
}

/* "Thu 17", "09:00": a post's day, or its time on the launch day itself. */
export function whenLabel(post: MadePost, launchAt: string): string {
  const at = new Date(post.at);
  const day = new Date(launchAt);
  if (at.toDateString() === day.toDateString()) {
    return at.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  }
  return `${at.toLocaleDateString("en-GB", { weekday: "short" })} ${at.getDate()}`;
}

export function shortDay(iso: string): string {
  const d = new Date(iso);
  return `${d.toLocaleDateString("en-GB", { weekday: "short" })} ${d.getDate()} ${d.toLocaleDateString("en-GB", { month: "short" })}`;
}

export function holdLine(launch: Pick<MadeLaunch, "hold" | "pageUrl" | "holdUntil">): string {
  if (launch.hold === "page") return `${(launch.pageUrl ?? "").replace(/^https?:\/\//, "")} is live`;
  if (launch.hold === "time") return launch.holdUntil ? `${shortDay(launch.holdUntil)}, ${new Date(launch.holdUntil).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}` : "a time";
  return "";
}
