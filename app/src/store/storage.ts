/* What brindle could give back on disk (GET /storage's `reclaimable`), shared
   by Settings › Storage and the Inbox's nudge. The report is slow (the daemon
   measures every worktree), so the Inbox reads it at most once an hour and
   Settings, which reads it anyway, keeps the figure current: a Clean there
   lowers the nudge at once. An engine without the route leaves it null. The
   engine answers with its last report while it measures on its own thread:
   a report with nothing measured yet notes nothing, and while it is still
   measuring the figure is read again every AGAIN_MS (while anyone listens). */

import { useEffect, useState } from "react";
import { storagePending, type DaemonClient } from "../api/client";

/* Above this the Inbox suggests a clean. */
export const NUDGE_BYTES = 5 * 1024 ** 3;
const STALE_MS = 60 * 60 * 1000;
const AGAIN_MS = 2000;

const GB = 1024 ** 3;
const MB = 1024 ** 2;

/* Bytes as the engine's disk.human writes them: "4.2 GB", "310 MB". */
export function bytes(n: number): string {
  return n >= GB / 10 ? `${(n / GB).toFixed(1)} GB` : `${Math.round(n / MB)} MB`;
}

/* `started`: when the read behind the figure began. A read that began before
   the one already noted is older news (heavy-lane reads can land out of
   order) and is dropped. `failedAt`: a failed read counts like a successful
   one for the hourly limit. */
let last: { started: number; reclaimable: number } | null = null;
let failedAt = 0;
let reading: Promise<void> | null = null;
const listeners = new Set<() => void>();
let clock = 0;

/* A strictly increasing start stamp for a read (Date.now() can repeat). */
export function readStarted(): number {
  clock = Math.max(clock + 1, Date.now());
  return clock;
}

/* A report read that began at `started` (or a clean just done) sets the
   shared figure, unless a newer read has set it already. */
export function noteReclaimable(reclaimable: number, started: number): void {
  if (last && started < last.started) return;
  last = { started, reclaimable };
  for (const l of listeners) l();
}

/* The shared figure, or null when none was read. */
export function currentReclaimable(): number | null {
  return last?.reclaimable ?? null;
}

/* For tests: forget the figure. */
export function forgetReclaimable(): void {
  last = null;
  failedAt = 0;
  reading = null;
}

/* One read of the report; again shortly while the engine is still measuring. */
function read(client: Pick<DaemonClient, "storage">): void {
  const started = readStarted();
  let pending = false;
  reading = client.storage().then(
    (r) => {
      if (r.measured_at !== null) noteReclaimable(r.reclaimable, started);
      if (r.error) failedAt = Date.now();
      pending = storagePending(r);
    },
    () => {
      failedAt = Date.now();
    },
  ).finally(() => {
    reading = null;
    if (pending) {
      window.setTimeout(() => {
        if (!reading && listeners.size > 0) read(client);
      }, AGAIN_MS);
    }
  });
}

/* The figure, reading the report when there is none or it is over an hour
   old, and not within an hour of a failed read. */
export function useReclaimable(client: Pick<DaemonClient, "storage">): number | null {
  const [value, setValue] = useState(currentReclaimable());
  useEffect(() => {
    const update = () => setValue(currentReclaimable());
    listeners.add(update);
    const now = Date.now();
    if (!reading && now - failedAt > STALE_MS && (!last || now - last.started > STALE_MS)) read(client);
    update();
    return () => {
      listeners.delete(update);
    };
  }, [client]);
  return value;
}

/* ---- What this machine remembers for the person (Team chat card c2; spec.md 5.7) ----
   The Inbox's filter by who an item is from, the last conversation open, and whether the Inbox's first-use
   hint was dismissed. Storage can be blocked: each read falls back, each write lasts this launch. */

export type InboxFilter = "all" | "people" | "yours" | "agents";
const FILTER_KEY = "brindle.inbox.filter";
const LAST_CONV_KEY = "brindle.chat.lastConv";
const HINT_KEY = "brindle.inbox.chatHintDismissed";
const FILTERS: InboxFilter[] = ["all", "people", "yours", "agents"];

function readKey(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeKey(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Kept for this launch only.
  }
}

/* The filter is the person's (UC-83: per person on this device): kept under their account when it is known,
   and under the device's own key while no one is signed in to Team chat. */
const filterKey = (person?: string | null) => (person ? `${FILTER_KEY}:${person}` : FILTER_KEY);

export function inboxFilter(person?: string | null): InboxFilter {
  const saved = readKey(filterKey(person));
  return FILTERS.includes(saved as InboxFilter) ? (saved as InboxFilter) : "all";
}
export const saveInboxFilter = (filter: InboxFilter, person?: string | null) => writeKey(filterKey(person), filter);

export const lastConv = (): string | null => readKey(LAST_CONV_KEY) || null;
export const saveLastConv = (conv: string) => writeKey(LAST_CONV_KEY, conv);

export const chatHintDismissed = () => readKey(HINT_KEY) === "1";
export const dismissChatHint = () => writeKey(HINT_KEY, "1");

/* Permission requests set aside with Later (UC-24), by request (askKey). One new request on a card makes
   the card ask again. The newest are kept. */
const ASIDE_KEY = "brindle.inbox.permissionAside";
function asideKeys(): string[] {
  try {
    const saved = JSON.parse(readKey(ASIDE_KEY) ?? "[]") as unknown;
    return Array.isArray(saved) ? (saved as string[]) : [];
  } catch {
    return [];
  }
}
export function isSetAside(keys: string[]): boolean {
  const kept = new Set(asideKeys());
  return keys.length > 0 && keys.every((k) => kept.has(k));
}
export function setAsideRequests(keys: string[], aside: boolean): void {
  const rest = asideKeys().filter((k) => !keys.includes(k));
  writeKey(ASIDE_KEY, JSON.stringify((aside ? [...rest, ...keys] : rest).slice(-200)));
}

/* What became of a teammate's note on its Inbox card (UC-23), so the card offers the choice once: the
   sessions it was passed to, those asked for and not yet reached, or that the person answers it themself. */
export interface PassedOn {
  done: { root: string; handle: string; how: "information" | "instruction" }[];
  left?: string[];
  mine?: boolean;
}
const passedKey = (item: string, person?: string | null) => `brindle.inbox.passOn:${person ?? ""}:${item}`;

export function passedOn(item: string, person?: string | null): PassedOn {
  try {
    const saved = JSON.parse(readKey(passedKey(item, person)) ?? "") as PassedOn;
    return Array.isArray(saved.done) ? saved : { done: [] };
  } catch {
    return { done: [] };
  }
}
export const savePassedOn = (item: string, value: PassedOn, person?: string | null) =>
  writeKey(passedKey(item, person), JSON.stringify(value));
