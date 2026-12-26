import type { Platform } from "../types";

/* What Set up, Team and Pause show. Fixture data stands in for the engine (fixtures.ts) until these screens are wired to it. */

export type Voice = "Plain" | "Warm" | "Technical";
export const VOICES: Voice[] = ["Plain", "Warm", "Technical"];

/* An account Set up offers to connect. */
export interface SetupAccount {
  id: string;
  /* The Encore server's id for it, once the server has listed it or a login connected it. */
  serverId?: string;
  platform: Platform;
  name: string;
  handle: string;
  /* The group Accounts files it under once connected. */
  group: string;
  connected?: boolean;
}

/* A source Set up suggests adding. */
export interface SetupSource {
  id: string;
  kind: "github" | "site" | "feed";
  name: string;
  detail: string;
}

/* A past post that shows how the person sounds. A sample saved earlier is only its words. */
export interface VoiceSample {
  id: string;
  text: string;
  platform?: Platform;
  date: string;
}

/* What the engine holds of Set up (GET|PUT /media/setup): `done` is set only once all of it is saved. */
export interface SavedSetup {
  done: boolean;
  accounts: { id: string; platform: Platform; handle: string }[];
  sources: { id: string; kind: SetupSource["kind"]; name: string }[];
  samples: string[];
  neverSay: string[];
  voice: Voice | "";
  approve: boolean;
}

export interface SetupData {
  accounts: SetupAccount[];
  sources: SetupSource[];
  samples: VoiceSample[];
  neverSay: string[];
  /* With a real engine the person types their own: a handle on each network, and their sources' addresses. */
  typed?: boolean;
  /* The first post, worded once per voice, and the card that goes with it. The demo's only: the engine writes none. */
  preview?: {
    brand: string;
    handle: string;
    when: string;
    text: Record<Voice, string>;
    /* `photo`, when there is one, is the link's picture, drawn under the card's words in place of the brand colour. */
    card: { kicker: string; big: string; lines: string[]; photo?: { url: string; alt: string } };
  };
}

export type Role = "Owner" | "Approver" | "Outreach" | "Viewer";
export const ROLES: Role[] = ["Owner", "Approver", "Outreach", "Viewer"];

/* What a role may do: the five columns of the people table. */
export type Capability = "posts" | "replies" | "handoffs" | "private" | "accounts";
export const CAPABILITIES: { id: Capability; label: string }[] = [
  { id: "posts", label: "Posts" },
  { id: "replies", label: "Replies" },
  { id: "handoffs", label: "Handoffs" },
  { id: "private", label: "Private" },
  { id: "accounts", label: "Accounts" },
];

export interface Person {
  id: string;
  name: string;
  note: string;
  role: Role;
  /* "Thu 17 – Fri 18": the days they are away. */
  away?: string;
  tone?: number;
  /* A group of people rather than one. */
  group?: boolean;
  /* Invited, not yet joined: the invite is recorded and no mail is sent. */
  pending?: boolean;
}

/* A job that needs someone while a person is away. */
export interface CoverageJob {
  id: string;
  label: string;
  /* What a person needs to be able to do it. */
  needs: Capability;
}

export interface Launch {
  id: string;
  title: string;
  detail: string;
  when: string;
}

export interface LaunchChoice {
  id: "approver" | "phone" | "hold";
  label: string;
  detail: string;
  suggested?: boolean;
  /* The person this choice hands the launch to. */
  personId?: string | null;
}

/* Who the engine has saved to cover a launch, and whether they still can. */
export interface Coverage {
  launchId: string;
  choice: LaunchChoice["id"];
  personId: string | null;
  eligible: boolean;
}

export interface TeamData {
  people: Person[];
  away: { personId: string; range: string } | null;
  jobs: CoverageJob[];
  launch: Launch | null;
  choices: LaunchChoice[];
  coverage: Coverage | null;
}

/* Why an account is paused, and what waits on it. */
export interface PauseInfo {
  accountId: string;
  /* A sign-in the platform stopped accepting, or the person's own pause. */
  kind: "sign-in" | "manual";
  date: string;
  reason: string;
  at: string;
  canReconnect: string;
  maybeSent?: { time: string; title: string; note: string };
  held: { id: string; when: string; title: string; note: string }[];
  /* Held items past the first few, folded under "more this week". */
  more: { id: string; when: string; title: string; note: string }[];
  told: { id: string; at: string; name: string; note: string; tone?: number; both?: boolean }[];
  /* How the person last chose to resume, kept by the engine. */
  mode?: ResumeMode;
  askAgain?: boolean;
}

export type ResumeMode = "all" | "one";

/* GET|PUT /media/accounts/{id}/pause: the rest of PauseInfo is there only while the account is paused. */
export type PauseState = { accountId: string; paused: boolean; mode: ResumeMode; askAgain: boolean } & Partial<PauseInfo>;
